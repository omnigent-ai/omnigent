"""Adaptive multi-model local dictation engine (``OMNIGENT_DICTATION_ENGINE=local``).

Automatically inspects the configured model directory and dispatches to
the optimal local inference backend for the model family found on disk:

- **Cohere Transcribe 2 / 2 Nano ONNX** (``cohere-encoder*.onnx`` +
  ``cohere-decoder*.onnx`` + ``tokens.txt``) → :class:`CohereDictationEngine`
  (zero-copy ``OrtValue`` KV-cache, multi-worker pool, 14 languages).
- **Sherpa-ONNX Streaming Transducers** (``encoder*.onnx`` +
  ``decoder*.onnx`` + ``joiner*.onnx`` + ``tokens.txt`` — Nemotron 0.6B,
  Zipformer, streaming Parakeet) → multi-worker ``OnlineRecognizer`` pool
  with optional online punctuation.
- **Sherpa-ONNX Offline Models** (Whisper ONNX, Moonshine, SenseVoice,
  Paraformer) → multi-worker ``OfflineRecognizer`` pool wrapped with
  :class:`SpeechSegmenterStream` (adaptive VAD, prefill hysteresis,
  pause-midpoint splitting, and recursive bisection).

When ``OMNIGENT_DICTATION_MODEL_DIR`` is unset, auto-discovers installed
models under ``~/.omnigent/models/dictation/`` in priority order:
``cohere/`` → ``asr/`` → root directory.
"""

from __future__ import annotations

import concurrent.futures
import importlib.util
import logging
import os
import queue
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from omnigent.server.dictation import (
    MODEL_DIR_ENV,
    REASON_EXTRA_NOT_INSTALLED,
    REASON_MODELS_MISSING,
    SAMPLE_RATE,
    DictationEngine,
    DictationStreamHandle,
    SherpaDictationEngine,
    _pick_model_file,
    _punct_dir,
)
from omnigent.server.dictation_cohere import (
    COHERE_LANGUAGE_ENV,
    CohereDictationEngine,
    cohere_model_files,
    resolve_worker_topology,
)
from omnigent.server.dictation_gguf import (
    GgufDictationEngine,
    find_gguf_model,
    find_transcribe_library,
)
from omnigent.server.dictation_segmenter import SpeechSegmenterStream

_logger = logging.getLogger(__name__)

ModelFamily = Literal[
    "gguf_transcribe_cpp",
    "cohere_onnx",
    "sherpa_online_transducer",
    "sherpa_whisper",
    "sherpa_moonshine",
    "sherpa_sense_voice",
    "sherpa_paraformer",
]


@dataclass(frozen=True)
class ModelSpec:
    """Detected local ASR model family and resolved artifact paths."""

    family: ModelFamily
    model_dir: Path
    files: dict[str, Path]


def _pick_tokens_file(model_dir: Path) -> Path | None:
    direct = model_dir / "tokens.txt"
    if direct.is_file():
        return direct
    matches = sorted(model_dir.glob("*tokens.txt"))
    return matches[0] if matches else None


def detect_model_spec(model_dir: Path) -> ModelSpec | None:
    """Inspect *model_dir* (or a ``.gguf`` file) and identify the ASR model family."""
    # 0. Native GGUF via transcribe.cpp (fastest load + highest single-stream RTFx)
    gguf_file = find_gguf_model(model_dir)
    if gguf_file is not None:
        return ModelSpec(
            family="gguf_transcribe_cpp",
            model_dir=gguf_file.parent,
            files={"gguf": gguf_file},
        )

    if not model_dir.is_dir():
        return None

    # 1. Cohere Transcribe 2 / 2 Nano ONNX (highest pure-PyPI speed/accuracy)
    cohere_enc = _pick_model_file(model_dir, "cohere-encoder")
    cohere_dec = _pick_model_file(model_dir, "cohere-decoder")
    tokens = _pick_tokens_file(model_dir)
    if cohere_enc is not None and cohere_dec is not None and tokens is not None:
        return ModelSpec(
            family="cohere_onnx",
            model_dir=model_dir,
            files={"encoder": cohere_enc, "decoder": cohere_dec, "tokens": tokens},
        )

    if tokens is None:
        return None

    # 2. Moonshine ONNX (4-graph architecture)
    preprocess = _pick_model_file(model_dir, "preprocess")
    encode = _pick_model_file(model_dir, "encode")
    uncached = _pick_model_file(model_dir, "uncached_decode")
    cached = _pick_model_file(model_dir, "cached_decode")
    if preprocess and encode and uncached and cached:
        return ModelSpec(
            family="sherpa_moonshine",
            model_dir=model_dir,
            files={
                "preprocessor": preprocess,
                "encoder": encode,
                "uncached_decoder": uncached,
                "cached_decoder": cached,
                "tokens": tokens,
            },
        )

    # 3. Streaming transducer (encoder + decoder + joiner + tokens.txt)
    encoder = _pick_model_file(model_dir, "encoder")
    decoder = _pick_model_file(model_dir, "decoder")
    joiner = _pick_model_file(model_dir, "joiner")
    if encoder is not None and decoder is not None and joiner is not None:
        return ModelSpec(
            family="sherpa_online_transducer",
            model_dir=model_dir,
            files={"encoder": encoder, "decoder": decoder, "joiner": joiner, "tokens": tokens},
        )

    # 4. Whisper ONNX (*encoder*.onnx + *decoder*.onnx + *tokens.txt, no joiner)
    whisper_enc = encoder or _pick_model_file(model_dir, "*encoder")
    whisper_dec = decoder or _pick_model_file(model_dir, "*decoder")
    if whisper_enc is not None and whisper_dec is not None:
        return ModelSpec(
            family="sherpa_whisper",
            model_dir=model_dir,
            files={"encoder": whisper_enc, "decoder": whisper_dec, "tokens": tokens},
        )

    # 5. Single-file offline models (SenseVoice or Paraformer)
    single_model = _pick_model_file(model_dir, "model")
    if single_model is not None:
        name_hint = f"{model_dir.name}/{single_model.name}".lower()
        family: ModelFamily = "sherpa_sense_voice" if "sense" in name_hint else "sherpa_paraformer"
        return ModelSpec(
            family=family,
            model_dir=model_dir,
            files={"model": single_model, "tokens": tokens},
        )

    return None


def resolve_local_model_spec() -> ModelSpec | None:
    """Resolve the active model spec from ``OMNIGENT_DICTATION_MODEL_DIR`` or default roots."""
    override = os.environ.get(MODEL_DIR_ENV, "").strip()
    if override:
        return detect_model_spec(Path(override).expanduser())

    root = (Path.home() / ".omnigent" / "models" / "dictation").expanduser()
    for candidate in (root / "cohere", root / "asr", root):
        spec = detect_model_spec(candidate)
        if spec is not None:
            return spec
    return None


def _runtime_installed_for(family: ModelFamily) -> bool:
    if importlib.util.find_spec("numpy") is None:
        return False
    if family == "gguf_transcribe_cpp":
        return find_transcribe_library() is not None
    if family == "cohere_onnx":
        return importlib.util.find_spec("onnxruntime") is not None
    return importlib.util.find_spec("sherpa_onnx") is not None


def local_available() -> tuple[bool, str | None]:
    """Availability probe for the adaptive local engine (loads no weights)."""
    spec = resolve_local_model_spec()
    if spec is None:
        # Distinguish missing runtime vs missing models when no model dir is populated.
        has_any_runtime = (
            find_transcribe_library() is not None
            or importlib.util.find_spec("onnxruntime") is not None
            or importlib.util.find_spec("sherpa_onnx") is not None
        )
        if not has_any_runtime or importlib.util.find_spec("numpy") is None:
            return False, REASON_EXTRA_NOT_INSTALLED
        return False, REASON_MODELS_MISSING
    if not _runtime_installed_for(spec.family):
        return False, REASON_EXTRA_NOT_INSTALLED
    return True, None


class _MultiWorkerOfflineSherpaEngine:
    """Core-partitioned pool of ``sherpa_onnx.OfflineRecognizer`` workers + SpeechSegmenter."""

    def __init__(
        self,
        spec: ModelSpec,
        *,
        workers: Sequence[Any] | None = None,
        language: str | None = None,
    ) -> None:
        self.spec = spec
        self._pool: queue.Queue[Any] = queue.Queue()
        if workers is not None:
            worker_list = list(workers)
            if not worker_list:
                raise ValueError("workers must not be empty")
            for worker in worker_list:
                self._pool.put(worker)
            self.worker_count = len(worker_list)
            return

        topology = resolve_worker_topology(has_accelerator=False)
        self.worker_count = topology.workers
        resolved_lang = (
            language if language is not None else os.environ.get(COHERE_LANGUAGE_ENV, "auto")
        ).strip() or "auto"
        _logger.info(
            "Loading %s from %s (workers=%d, threads=%d, language=%s)",
            spec.family,
            spec.model_dir,
            topology.workers,
            topology.intra_op_threads,
            resolved_lang,
        )
        for _ in range(topology.workers):
            self._pool.put(
                _build_sherpa_offline_recognizer(
                    spec,
                    num_threads=topology.intra_op_threads,
                    language=resolved_lang,
                )
            )

    def transcribe_samples(self, samples: Any) -> str:
        """Decode float32 16 kHz audio on the next idle offline recognizer worker."""
        recognizer = self._pool.get()
        try:
            if hasattr(recognizer, "transcribe_samples"):
                return recognizer.transcribe_samples(samples)
            stream = recognizer.create_stream()
            stream.accept_waveform(SAMPLE_RATE, samples)
            recognizer.decode_stream(stream)
            return str(stream.result.text).strip()
        finally:
            self._pool.put(recognizer)

    def transcribe_batch(self, clips: Sequence[Any]) -> list[str]:
        """Distribute multiple audio clips across the worker pool in parallel."""
        if not clips:
            return []
        if self.worker_count <= 1 or len(clips) == 1:
            return [self.transcribe_samples(clip) for clip in clips]
        with concurrent.futures.ThreadPoolExecutor(max_workers=self.worker_count) as executor:
            return list(executor.map(self.transcribe_samples, clips))

    def create_stream(self) -> DictationStreamHandle:
        """Open a segmented stream backed by the multi-worker offline pool."""
        return SpeechSegmenterStream(self.transcribe_samples)


def _build_sherpa_offline_recognizer(
    spec: ModelSpec,
    *,
    num_threads: int,
    language: str,
) -> Any:
    import sherpa_onnx  # type: ignore[import-not-found]

    files = spec.files
    if spec.family == "sherpa_whisper":
        return sherpa_onnx.OfflineRecognizer.from_whisper(
            encoder=str(files["encoder"]),
            decoder=str(files["decoder"]),
            tokens=str(files["tokens"]),
            language="" if language == "auto" else language,
            num_threads=num_threads,
            provider="cpu",
        )
    if spec.family == "sherpa_moonshine":
        return sherpa_onnx.OfflineRecognizer.from_moonshine(
            preprocessor=str(files["preprocessor"]),
            encoder=str(files["encoder"]),
            uncached_decoder=str(files["uncached_decoder"]),
            cached_decoder=str(files["cached_decoder"]),
            tokens=str(files["tokens"]),
            num_threads=num_threads,
            provider="cpu",
        )
    if spec.family == "sherpa_sense_voice":
        return sherpa_onnx.OfflineRecognizer.from_sense_voice(
            model=str(files["model"]),
            tokens=str(files["tokens"]),
            language=language,
            use_itn=True,
            num_threads=num_threads,
            provider="cpu",
        )
    if spec.family == "sherpa_paraformer":
        return sherpa_onnx.OfflineRecognizer.from_paraformer(
            paraformer=str(files["model"]),
            tokens=str(files["tokens"]),
            num_threads=num_threads,
            provider="cpu",
        )
    raise RuntimeError(f"unsupported offline sherpa model family: {spec.family}")


def build_local_engine(model_dir: Path | None = None) -> DictationEngine:
    """Build the optimal local :class:`DictationEngine` for the installed model."""
    spec = detect_model_spec(model_dir) if model_dir is not None else resolve_local_model_spec()
    if spec is None:
        raise RuntimeError(f"dictation unavailable: {REASON_MODELS_MISSING}")
    if not _runtime_installed_for(spec.family):
        raise RuntimeError(f"dictation unavailable: {REASON_EXTRA_NOT_INSTALLED}")

    if spec.family == "gguf_transcribe_cpp":
        return GgufDictationEngine(spec.files["gguf"])

    if spec.family == "cohere_onnx":
        if cohere_model_files(spec.model_dir) is None:
            raise RuntimeError(f"dictation unavailable: {REASON_MODELS_MISSING}")
        return CohereDictationEngine(spec.model_dir)

    if spec.family == "sherpa_online_transducer":
        return SherpaDictationEngine(spec.model_dir, _punct_dir())

    return _MultiWorkerOfflineSherpaEngine(spec)
