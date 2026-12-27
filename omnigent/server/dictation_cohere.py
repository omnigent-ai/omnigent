"""Local Cohere Transcribe 2 Nano dictation engine via ONNX Runtime.

Provides an opt-in, offline, 14-language speech-to-text engine backed by
``cohere-transcribe-2.0-nano`` ONNX weights (encoder + decoder +
``tokens.txt``). Selected via ``OMNIGENT_DICTATION_ENGINE=cohere``.

Key properties:
- **Zero heavyweight dependencies**: requires only ``onnxruntime`` and
  ``numpy`` (imported lazily). Feature extraction uses a pure-NumPy
  128-bin NeMo log-mel spectrogram matching ``sherpa-onnx`` / NeMo.
- **Cross-platform adaptive inference**: automatically selects the best
  available ONNX Runtime execution provider (CUDA, CoreML, DirectML, or
  CPU) and partitions CPU threads across a multi-worker session pool so
  concurrent dictation streams execute in parallel without lock
  contention.
- **Zero-copy KV-cache decoding**: keeps ``cross_k``/``cross_v`` and
  autoregressive self-attention KV caches in ORT native ``OrtValue``
  memory across decode steps, avoiding per-token NumPy conversions.
- **Display-ready output**: Cohere Transcribe 2 Nano emits punctuated,
  properly cased text natively across 14 languages (plus automatic
  language detection), with ``verbatim`` or ``clean`` transcript modes.
"""

from __future__ import annotations

import concurrent.futures
import importlib.util
import logging
import os
import queue
import re
import time
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from omnigent.server.dictation import (
    MODEL_DIR_ENV,
    REASON_EXTRA_NOT_INSTALLED,
    REASON_MODELS_MISSING,
    SAMPLE_RATE,
    DictationUpdate,
    _pick_model_file,
    max_streams,
)

_logger = logging.getLogger(__name__)

COHERE_LANGUAGE_ENV = "OMNIGENT_DICTATION_LANGUAGE"
COHERE_TRANSCRIPT_MODE_ENV = "OMNIGENT_DICTATION_TRANSCRIPT_MODE"
COHERE_PROVIDERS_ENV = "OMNIGENT_DICTATION_PROVIDERS"
COHERE_THREADS_ENV = "OMNIGENT_DICTATION_THREADS"
COHERE_WORKERS_ENV = "OMNIGENT_DICTATION_WORKERS"

SUPPORTED_LANGUAGES: frozenset[str] = frozenset(
    {"ar", "de", "el", "en", "es", "fr", "it", "ja", "ko", "nl", "pl", "pt", "vi", "zh"}
)
TRANSCRIPT_MODES: frozenset[str] = frozenset({"verbatim", "clean"})

_PROMPT_TEMPLATE: tuple[str, ...] = (
    "\u2581",
    "<|startofcontext|>",
    "<|startoftranscript|>",
    "<|pnc|>",
    "<|{mode}|>",
    "<|{lang}|>",
)
_EOS_TOKEN_ID = 3  # <|endoftext|>
_BYTE_TOKEN_RE = re.compile(r"<0x([0-9A-Fa-f]{2})>")

# NeMo 128-bin log-mel parameters matching Cohere Transcribe 2 / sherpa-onnx.
_N_FFT = 512
_WIN_LENGTH = 400
_HOP_LENGTH = 160
_N_MELS = 128
_PREEMPH = 0.97
_LOG_GUARD = 2.0**-24

# Streaming VAD / chunking defaults tuned for interactive dictation.
_DEFAULT_SPEECH_RMS_THRESHOLD = 0.0005
_DEFAULT_SILENCE_ENDPOINT_S = 1.2
_DEFAULT_MIN_SPEECH_S = 0.25
_DEFAULT_MAX_UTTERANCE_S = 25.0
_DEFAULT_PARTIAL_INTERVAL_S = 1.2
_DEFAULT_PARTIAL_MIN_AUDIO_S = 0.8

_PREFERRED_ACCELERATOR_PROVIDERS: tuple[str, ...] = (
    "CUDAExecutionProvider",
    "CoreMLExecutionProvider",
    "DmlExecutionProvider",
)
_CPU_PROVIDER = "CPUExecutionProvider"

_mel_cache: tuple[Any, Any] | None = None


def cohere_model_dir() -> Path:
    """Resolve the directory holding Cohere Transcribe 2 Nano ONNX files."""
    override = os.environ.get(MODEL_DIR_ENV, "").strip()
    if override:
        return Path(override).expanduser()
    return (Path.home() / ".omnigent" / "models" / "dictation" / "cohere").expanduser()


def cohere_model_files(model_dir: Path) -> dict[str, Path] | None:
    """Locate encoder, decoder, and ``tokens.txt`` in *model_dir*, preferring int8."""
    tokens = model_dir / "tokens.txt"
    encoder = _pick_model_file(model_dir, "cohere-encoder") or _pick_model_file(
        model_dir, "encoder"
    )
    decoder = _pick_model_file(model_dir, "cohere-decoder") or _pick_model_file(
        model_dir, "decoder"
    )
    if not tokens.is_file() or encoder is None or decoder is None:
        return None
    return {"tokens": tokens, "encoder": encoder, "decoder": decoder}


def cohere_available() -> tuple[bool, str | None]:
    """Availability probe for the Cohere engine (loads no weights)."""
    if (
        importlib.util.find_spec("onnxruntime") is None
        or importlib.util.find_spec("numpy") is None
    ):
        return False, REASON_EXTRA_NOT_INSTALLED
    if cohere_model_files(cohere_model_dir()) is None:
        return False, REASON_MODELS_MISSING
    return True, None


def select_execution_providers(
    available_providers: Sequence[str],
    override: str | None = None,
) -> list[str]:
    """Choose the best ONNX Runtime execution providers for the current host.

    Honors a comma-separated *override* (e.g. ``"cpu"`` or
    ``"CUDAExecutionProvider,CPUExecutionProvider"``) when provided;
    otherwise prefers the highest-priority accelerator present on the
    machine and always appends ``CPUExecutionProvider`` as a fallback.
    """
    available_set = set(available_providers)
    raw = (override if override is not None else os.environ.get(COHERE_PROVIDERS_ENV, "")).strip()
    if raw:
        aliases = {
            "cpu": _CPU_PROVIDER,
            "cuda": "CUDAExecutionProvider",
            "coreml": "CoreMLExecutionProvider",
            "dml": "DmlExecutionProvider",
            "directml": "DmlExecutionProvider",
        }
        chosen: list[str] = []
        for token in (part.strip() for part in raw.split(",") if part.strip()):
            provider = aliases.get(token.lower(), token)
            if provider in available_set and provider not in chosen:
                chosen.append(provider)
        if _CPU_PROVIDER in available_set and _CPU_PROVIDER not in chosen:
            chosen.append(_CPU_PROVIDER)
        return chosen or [_CPU_PROVIDER]

    providers = [p for p in _PREFERRED_ACCELERATOR_PROVIDERS if p in available_set]
    if _CPU_PROVIDER in available_set or not providers:
        providers.append(_CPU_PROVIDER)
    return providers


@dataclass(frozen=True)
class WorkerTopology:
    """Resolved worker-pool and per-session intra-op thread configuration."""

    workers: int
    intra_op_threads: int


def resolve_worker_topology(
    *,
    cpu_count: int | None = None,
    stream_cap: int | None = None,
    has_accelerator: bool = False,
    workers_override: str | None = None,
    threads_override: str | None = None,
) -> WorkerTopology:
    """Partition host CPU cores across concurrent inference workers.

    On GPU/CoreML/DirectML hosts, defaults to 1 worker to avoid
    duplicating accelerator memory; on CPU hosts, scales workers up to
    ``min(stream_cap, max(1, cpu_count // 2), 4)`` and assigns each
    worker ``max(1, cpu_count // workers)`` intra-op threads to prevent
    thread oversubscription.
    """
    cores = max(1, cpu_count if cpu_count is not None else (os.cpu_count() or 1))
    cap = max(1, stream_cap if stream_cap is not None else max_streams())

    raw_workers = (
        workers_override
        if workers_override is not None
        else os.environ.get(COHERE_WORKERS_ENV, "")
    ).strip()
    workers = _parse_positive_int(raw_workers)
    if workers is None:
        workers = 1 if has_accelerator else min(cap, max(1, cores // 2), 4)

    raw_threads = (
        threads_override
        if threads_override is not None
        else os.environ.get(COHERE_THREADS_ENV, "")
    ).strip()
    threads = _parse_positive_int(raw_threads)
    if threads is None:
        threads = max(1, cores // workers)

    return WorkerTopology(workers=workers, intra_op_threads=threads)


def _parse_positive_int(raw: str) -> int | None:
    try:
        value = int(raw)
    except ValueError:
        return None
    return value if value > 0 else None


def _get_mel_tables() -> tuple[Any, Any]:
    """Build and cache the Slaney 128-mel filterbank and padded Hann window."""
    global _mel_cache
    if _mel_cache is not None:
        return _mel_cache

    import numpy as np

    f_min, f_sp = 0.0, 200.0 / 3.0
    min_log_hz = 1000.0
    min_log_mel = (min_log_hz - f_min) / f_sp
    logstep = np.log(6.4) / 27.0

    def hz_to_mel(hz: float) -> float:
        if hz >= min_log_hz:
            return float(min_log_mel + np.log(hz / min_log_hz) / logstep)
        return (hz - f_min) / f_sp

    def mel_to_hz(mel: Any) -> Any:
        linear = f_min + f_sp * mel
        log_part = min_log_hz * np.exp(logstep * np.maximum(mel - min_log_mel, 0.0))
        return np.where(mel >= min_log_mel, log_part, linear)

    n_freqs = _N_FFT // 2 + 1
    fft_freqs = np.linspace(0.0, SAMPLE_RATE / 2.0, n_freqs, dtype=np.float64)
    mel_pts = np.linspace(hz_to_mel(0.0), hz_to_mel(SAMPLE_RATE / 2.0), _N_MELS + 2)
    hz_pts = mel_to_hz(mel_pts)
    fdiff = np.diff(hz_pts)
    ramps = hz_pts[:, None] - fft_freqs[None, :]

    weights = np.zeros((_N_MELS, n_freqs), dtype=np.float64)
    for idx in range(_N_MELS):
        lower = -ramps[idx] / fdiff[idx]
        upper = ramps[idx + 2] / fdiff[idx + 1]
        weights[idx] = np.maximum(0.0, np.minimum(lower, upper))
    weights *= (2.0 / (hz_pts[2 : _N_MELS + 2] - hz_pts[:_N_MELS]))[:, None]

    hann = np.zeros(_N_FFT, dtype=np.float32)
    pad = (_N_FFT - _WIN_LENGTH) // 2
    hann[pad : pad + _WIN_LENGTH] = np.hanning(_WIN_LENGTH).astype(np.float32)

    _mel_cache = (weights.astype(np.float32), hann)
    return _mel_cache


def compute_nemo_mel(samples: Any) -> Any:
    """Compute ``(1, 128, T)`` float32 NeMo log-mel features from 16 kHz audio."""
    import numpy as np

    audio = np.asarray(samples, dtype=np.float32)
    if audio.ndim > 1:
        audio = audio.mean(axis=1)
    if audio.size < _HOP_LENGTH * 2:
        raise ValueError("audio must contain at least two 10-ms frames")

    mel_fb, hann = _get_mel_tables()

    preemph = np.empty_like(audio)
    preemph[0] = audio[0]
    preemph[1:] = audio[1:] - _PREEMPH * audio[:-1]

    half = _N_FFT // 2
    padded = np.pad(preemph, (half, half), mode="constant")
    num_frames = 1 + (len(padded) - _N_FFT) // _HOP_LENGTH
    frames = np.lib.stride_tricks.as_strided(
        padded,
        shape=(num_frames, _N_FFT),
        strides=(padded.strides[0] * _HOP_LENGTH, padded.strides[0]),
    )

    spec = np.fft.rfft(frames * hann, n=_N_FFT, axis=1)
    power = (spec.real * spec.real + spec.imag * spec.imag).astype(np.float32)
    mel = np.log(power @ mel_fb.T + _LOG_GUARD)

    # Reference-centered mean/variance keeps constant log-floor bins at zero.
    mean = mel[0] + (mel - mel[0]).mean(axis=0)
    var = ((mel - mean) ** 2).sum(axis=0) / max(len(mel) - 1, 1)
    normalized = (mel - mean) / (np.sqrt(var) + 1e-5)
    return np.ascontiguousarray(normalized.T[np.newaxis], dtype=np.float32)


def load_tokens(tokens_path: Path) -> tuple[dict[str, int], list[str]]:
    """Load ``tokens.txt`` into symbol->id and id->symbol lookup tables."""
    symbols: dict[str, int] = {}
    with tokens_path.open(encoding="utf-8") as handle:
        for line in handle:
            stripped = line.rstrip("\n")
            if not stripped:
                continue
            token, idx_str = stripped.rsplit(" ", 1)
            symbols[token] = int(idx_str)
    id_to_token = [""] * (max(symbols.values(), default=-1) + 1)
    for token, idx in symbols.items():
        id_to_token[idx] = token
    return symbols, id_to_token


def build_prompt_ids(
    symbols: dict[str, int],
    *,
    language: str = "auto",
    transcript_mode: str = "verbatim",
) -> list[int]:
    """Build the 6-token Cohere Transcribe 2 decoder prompt."""
    lang = "unklang" if language == "auto" else language
    if lang not in SUPPORTED_LANGUAGES and lang != "unklang":
        raise ValueError(f"unsupported Cohere language: {language!r}")
    if transcript_mode not in TRANSCRIPT_MODES:
        raise ValueError(f"unsupported Cohere transcript mode: {transcript_mode!r}")
    return [symbols[token.format(lang=lang, mode=transcript_mode)] for token in _PROMPT_TEMPLATE]


def decode_token_ids(token_ids: Sequence[int], id_to_token: Sequence[str]) -> str:
    """Decode model output token IDs into display-ready UTF-8 text."""
    parts = [
        tok
        for idx in token_ids
        if 0 <= idx < len(id_to_token)
        and not ((tok := id_to_token[idx]).startswith("<|") and tok.endswith("|>"))
    ]
    raw = "".join(parts)
    buf = bytearray()
    pos = 0
    for match in _BYTE_TOKEN_RE.finditer(raw):
        buf += raw[pos : match.start()].encode("utf-8")
        buf += bytes([int(match.group(1), 16)])
        pos = match.end()
    buf += raw[pos:].encode("utf-8")
    text = buf.decode("utf-8", errors="replace").replace("\u2581", " ")
    return text[1:] if text.startswith(" ") else text


def _create_ort_session(
    model_path: Path,
    *,
    providers: Sequence[str],
    intra_op_threads: int,
) -> Any:
    import onnxruntime as ort  # type: ignore[import-not-found]

    opts = ort.SessionOptions()
    opts.log_severity_level = 3
    opts.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
    opts.execution_mode = ort.ExecutionMode.ORT_SEQUENTIAL
    opts.intra_op_num_threads = intra_op_threads
    opts.inter_op_num_threads = 1
    opts.enable_mem_pattern = True
    opts.enable_cpu_mem_arena = True
    return ort.InferenceSession(str(model_path), sess_options=opts, providers=list(providers))


class _CohereWorker:
    """Single ORT encoder/decoder session pair with zero-copy OrtValue KV-cache."""

    def __init__(
        self,
        encoder_path: Path,
        decoder_path: Path,
        *,
        providers: Sequence[str],
        intra_op_threads: int,
        prompt_ids: Sequence[int],
        id_to_token: Sequence[str],
    ) -> None:
        self._enc = _create_ort_session(
            encoder_path, providers=providers, intra_op_threads=intra_op_threads
        )
        self._dec = _create_ort_session(
            decoder_path, providers=providers, intra_op_threads=intra_op_threads
        )
        self._mel_name: str = self._enc.get_inputs()[0].name
        self._enc_out_names: list[str] = [out.name for out in self._enc.get_outputs()]
        self._dec_out_names: list[str] = [out.name for out in self._dec.get_outputs()]
        cache_dims = self._dec.get_inputs()[1].shape
        self._cache_shape: tuple[int, ...] = tuple(
            dim if isinstance(dim, int) else 1 for dim in cache_dims
        )
        self._prompt_ids = list(prompt_ids)
        self._id_to_token = list(id_to_token)

    def transcribe_samples(self, samples: Any) -> str:
        """Run encoder + autoregressive KV-cached greedy decode on float32 audio."""
        import numpy as np
        import onnxruntime as ort  # type: ignore[import-not-found]

        mel = compute_nemo_mel(samples)
        mel_ov = ort.OrtValue.ortvalue_from_numpy(mel)
        cross_k_ov, cross_v_ov = self._enc.run_with_ort_values(
            self._enc_out_names, {self._mel_name: mel_ov}
        )

        k_cache_ov = ort.OrtValue.ortvalue_from_numpy(
            np.zeros(self._cache_shape, dtype=np.float32)
        )
        v_cache_ov = ort.OrtValue.ortvalue_from_numpy(
            np.zeros(self._cache_shape, dtype=np.float32)
        )
        prompt_ov = ort.OrtValue.ortvalue_from_numpy(np.array([self._prompt_ids], dtype=np.int64))
        offset_buf = np.array(0, dtype=np.int64)
        offset_ov = ort.OrtValue.ortvalue_from_numpy(offset_buf)

        logits_ov, k_cache_ov, v_cache_ov = self._dec.run_with_ort_values(
            self._dec_out_names,
            {
                "tokens": prompt_ov,
                "in_n_layer_self_k_cache": k_cache_ov,
                "in_n_layer_self_v_cache": v_cache_ov,
                "n_layer_cross_k": cross_k_ov,
                "n_layer_cross_v": cross_v_ov,
                "offset": offset_ov,
            },
        )

        max_seq_len = self._cache_shape[3]
        budget = min(
            max(32, int(mel.shape[2] / 100 * 12)),
            max_seq_len - len(self._prompt_ids),
        )
        out_ids: list[int] = []
        next_id = int(np.argmax(logits_ov.numpy()[0, -1]))

        token_buf = np.empty((1, 1), dtype=np.int64)
        token_ov = ort.OrtValue.ortvalue_from_numpy(token_buf)
        step_offset = len(self._prompt_ids)
        step_inputs = {
            "tokens": token_ov,
            "in_n_layer_self_k_cache": k_cache_ov,
            "in_n_layer_self_v_cache": v_cache_ov,
            "n_layer_cross_k": cross_k_ov,
            "n_layer_cross_v": cross_v_ov,
            "offset": offset_ov,
        }

        for _ in range(budget):
            if next_id == _EOS_TOKEN_ID:
                break
            out_ids.append(next_id)
            token_buf[0, 0] = next_id
            offset_buf[...] = step_offset
            step_inputs["in_n_layer_self_k_cache"] = k_cache_ov
            step_inputs["in_n_layer_self_v_cache"] = v_cache_ov
            logits_ov, k_cache_ov, v_cache_ov = self._dec.run_with_ort_values(
                self._dec_out_names, step_inputs
            )
            step_offset += 1
            next_id = int(np.argmax(logits_ov.numpy()[0, -1]))

        return decode_token_ids(out_ids, self._id_to_token).strip()


class CohereDictationEngine:
    """Multi-worker Cohere Transcribe 2 Nano dictation engine.

    Maintains a bounded pool of independent ONNX Runtime worker sessions
    partitioned across available CPU cores (or a single session on GPU /
    CoreML / DirectML accelerators) so concurrent dictation streams run
    without serializing behind a single global lock.
    """

    def __init__(
        self,
        model_dir: Path,
        *,
        language: str | None = None,
        transcript_mode: str | None = None,
        workers: Sequence[Any] | None = None,
    ) -> None:
        """Load ONNX sessions eagerly (or accept pre-built *workers* in tests)."""
        self._pool: queue.Queue[Any] = queue.Queue()
        if workers is not None:
            worker_list = list(workers)
            if not worker_list:
                raise ValueError("workers must not be empty")
            for worker in worker_list:
                self._pool.put(worker)
            self.worker_count = len(worker_list)
            self.providers: list[str] = ["custom"]
            return

        import onnxruntime as ort  # type: ignore[import-not-found]

        files = cohere_model_files(model_dir)
        if files is None:
            raise RuntimeError(f"Cohere dictation model incomplete in {model_dir}")

        symbols, id_to_token = load_tokens(files["tokens"])
        resolved_lang = (
            language if language is not None else os.environ.get(COHERE_LANGUAGE_ENV, "auto")
        ).strip() or "auto"
        resolved_mode = (
            transcript_mode
            if transcript_mode is not None
            else os.environ.get(COHERE_TRANSCRIPT_MODE_ENV, "verbatim")
        ).strip() or "verbatim"
        prompt_ids = build_prompt_ids(
            symbols, language=resolved_lang, transcript_mode=resolved_mode
        )

        self.providers = select_execution_providers(ort.get_available_providers())
        has_accel = any(p != _CPU_PROVIDER for p in self.providers)
        topology = resolve_worker_topology(has_accelerator=has_accel)
        self.worker_count = topology.workers

        _logger.info(
            "Loading Cohere Transcribe 2 Nano from %s (providers=%s, workers=%d, threads=%d, "
            "language=%s, mode=%s)",
            model_dir,
            self.providers,
            topology.workers,
            topology.intra_op_threads,
            resolved_lang,
            resolved_mode,
        )
        for _ in range(topology.workers):
            self._pool.put(
                _CohereWorker(
                    files["encoder"],
                    files["decoder"],
                    providers=self.providers,
                    intra_op_threads=topology.intra_op_threads,
                    prompt_ids=prompt_ids,
                    id_to_token=id_to_token,
                )
            )

    def transcribe_samples(self, samples: Any) -> str:
        """Transcribe a 16 kHz mono float32 waveform using the next idle worker."""
        worker = self._pool.get()
        try:
            return worker.transcribe_samples(samples)
        finally:
            self._pool.put(worker)

    def transcribe_batch(self, clips: Sequence[Any]) -> list[str]:
        """Distribute multiple audio clips across the worker pool in parallel."""
        if not clips:
            return []
        if self.worker_count <= 1 or len(clips) == 1:
            return [self.transcribe_samples(clip) for clip in clips]
        with concurrent.futures.ThreadPoolExecutor(max_workers=self.worker_count) as executor:
            return list(executor.map(self.transcribe_samples, clips))

    def create_stream(self) -> _CohereStream:
        """Open a per-connection dictation stream backed by the worker pool."""
        return _CohereStream(self)


class _CohereStream:
    """Per-connection streaming wrapper with lightweight RMS VAD endpointing."""

    def __init__(
        self,
        engine: CohereDictationEngine,
        *,
        speech_rms_threshold: float = _DEFAULT_SPEECH_RMS_THRESHOLD,
        silence_endpoint_s: float = _DEFAULT_SILENCE_ENDPOINT_S,
        min_speech_s: float = _DEFAULT_MIN_SPEECH_S,
        max_utterance_s: float = _DEFAULT_MAX_UTTERANCE_S,
        partial_interval_s: float = _DEFAULT_PARTIAL_INTERVAL_S,
        partial_min_audio_s: float = _DEFAULT_PARTIAL_MIN_AUDIO_S,
    ) -> None:
        self._engine = engine
        self._speech_rms_threshold = speech_rms_threshold
        self._silence_endpoint_samples = int(silence_endpoint_s * SAMPLE_RATE)
        self._min_speech_samples = int(min_speech_s * SAMPLE_RATE)
        self._max_utterance_samples = int(max_utterance_s * SAMPLE_RATE)
        self._partial_interval_s = partial_interval_s
        self._partial_min_samples = int(partial_min_audio_s * SAMPLE_RATE)

        self._chunks: list[Any] = []
        self._buffered_samples = 0
        self._speech_samples = 0
        self._trailing_silence_samples = 0
        self._last_partial = ""
        self._last_partial_at = 0.0
        self._closed = False

    def _reset_utterance(self) -> None:
        self._chunks.clear()
        self._buffered_samples = 0
        self._speech_samples = 0
        self._trailing_silence_samples = 0
        self._last_partial = ""
        self._last_partial_at = 0.0

    def _flush_buffer(self) -> str:
        import numpy as np

        if self._speech_samples < self._min_speech_samples or not self._chunks:
            self._reset_utterance()
            return ""
        waveform = np.concatenate(self._chunks) if len(self._chunks) > 1 else self._chunks[0]
        self._reset_utterance()
        if waveform.size < _HOP_LENGTH * 2:
            return ""
        return self._engine.transcribe_samples(waveform)

    def feed_pcm16(self, data: bytes) -> DictationUpdate:
        """Buffer PCM16 audio, endpoint on pauses, and emit throttled partials."""
        import numpy as np

        if self._closed:
            return DictationUpdate(partial="")
        usable = len(data) - (len(data) % 2)
        if usable <= 0:
            return DictationUpdate(partial=self._last_partial)

        samples = np.frombuffer(data[:usable], dtype=np.int16).astype(np.float32) / 32768.0
        rms = float(np.sqrt(np.mean(samples * samples)))
        is_speech = rms >= self._speech_rms_threshold

        if is_speech:
            self._speech_samples += samples.size
            self._trailing_silence_samples = 0
        elif self._speech_samples > 0:
            self._trailing_silence_samples += samples.size
        else:
            # Ignore leading silence before speech starts.
            return DictationUpdate(partial="")

        self._chunks.append(samples)
        self._buffered_samples += samples.size

        if (
            self._buffered_samples >= self._max_utterance_samples
            or self._trailing_silence_samples >= self._silence_endpoint_samples
        ):
            finalized = self._flush_buffer()
            return DictationUpdate(partial="", finalized=finalized or None)

        now = time.monotonic()
        if (
            self._buffered_samples >= self._partial_min_samples
            and now - self._last_partial_at >= self._partial_interval_s
        ):
            waveform = np.concatenate(self._chunks) if len(self._chunks) > 1 else self._chunks[0]
            self._last_partial = self._engine.transcribe_samples(waveform)
            self._last_partial_at = now

        return DictationUpdate(partial=self._last_partial)

    def finish(self) -> str:
        """Flush any remaining buffered speech and return the final tail utterance."""
        if self._closed:
            return ""
        return self._flush_buffer()

    def close(self) -> None:
        """Release buffered audio idempotently."""
        self._closed = True
        self._reset_utterance()
