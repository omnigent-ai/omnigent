"""Reusable speech segmentation and pause-aware bisection for offline ASR engines.

Combines three techniques suited for interactive local dictation:

1. **Adaptive noise-floor VAD with onset/prefill/hangover hysteresis** —
   retains a short prefill buffer before speech onset so leading
   consonants are not clipped, while adapting to quiet studio mics and
   noisy rooms alike.
2. **Pause-midpoint splitting** — when a continuous utterance reaches
   ``max_utterance_s``, splits at the lowest-energy frame in the trailing
   window instead of cutting mid-word, carrying the remainder forward.
3. **Recursive pause-aware bisection** — if an offline recognizer raises
   on an overly long chunk, splits near the quietest center frame and
   joins the resulting transcripts.
"""

from __future__ import annotations

import time
from collections import deque
from collections.abc import Callable
from typing import Any

from omnigent.server.dictation import SAMPLE_RATE, DictationUpdate

_DEFAULT_MIN_RMS = 0.0005
_DEFAULT_SNR_FACTOR = 2.5
_DEFAULT_NOISE_ALPHA = 0.08
_DEFAULT_PREFILL_CHUNKS = 2
_DEFAULT_SILENCE_ENDPOINT_S = 1.2
_DEFAULT_MIN_SPEECH_S = 0.25
_DEFAULT_MAX_UTTERANCE_S = 25.0
_DEFAULT_PARTIAL_INTERVAL_S = 1.2
_DEFAULT_PARTIAL_MIN_AUDIO_S = 0.8
_MIN_BISECT_SAMPLES = 4000
_MIN_DECODE_SAMPLES = 320


def find_quietest_split(
    samples: Any,
    *,
    start_ratio: float = 0.5,
    end_ratio: float = 0.95,
    window_samples: int = 320,
) -> int:
    """Return the sample index of the lowest-energy window in ``[start, end]``."""
    import numpy as np

    total = len(samples)
    start = max(window_samples, int(total * start_ratio))
    end = min(total - window_samples, int(total * end_ratio))
    if end <= start:
        return total // 2

    region = samples[start:end]
    num_win = len(region) // window_samples
    if num_win <= 1:
        return (start + end) // 2

    trimmed = region[: num_win * window_samples].reshape(num_win, window_samples)
    energies = np.mean(trimmed * trimmed, axis=1)
    best_win = int(np.argmin(energies))
    return start + best_win * window_samples + window_samples // 2


def transcribe_with_bisection(
    transcribe_fn: Callable[[Any], str],
    samples: Any,
    *,
    min_samples: int = _MIN_BISECT_SAMPLES,
) -> str:
    """Transcribe *samples*, recursively bisecting at quiet midpoints on failure."""
    try:
        return transcribe_fn(samples)
    except Exception:
        if len(samples) <= min_samples:
            raise
        cut = find_quietest_split(samples, start_ratio=0.35, end_ratio=0.65)
        left = transcribe_with_bisection(transcribe_fn, samples[:cut], min_samples=min_samples)
        right = transcribe_with_bisection(transcribe_fn, samples[cut:], min_samples=min_samples)
        return " ".join(part for part in (left, right) if part).strip()


class SpeechSegmenterStream:
    """Reusable ``DictationStreamHandle`` adapter for any offline ASR callable.

    Accepts 16 kHz mono s16le PCM frames, buffers speech with prefill and
    adaptive VAD, endpoints on trailing pauses or pause-midpoint splits
    at ``max_utterance_s``, and emits throttled live partials.
    """

    def __init__(
        self,
        transcribe_fn: Callable[[Any], str],
        *,
        min_rms: float = _DEFAULT_MIN_RMS,
        snr_factor: float = _DEFAULT_SNR_FACTOR,
        prefill_chunks: int = _DEFAULT_PREFILL_CHUNKS,
        silence_endpoint_s: float = _DEFAULT_SILENCE_ENDPOINT_S,
        min_speech_s: float = _DEFAULT_MIN_SPEECH_S,
        max_utterance_s: float = _DEFAULT_MAX_UTTERANCE_S,
        partial_interval_s: float = _DEFAULT_PARTIAL_INTERVAL_S,
        partial_min_audio_s: float = _DEFAULT_PARTIAL_MIN_AUDIO_S,
    ) -> None:
        self._transcribe_fn = transcribe_fn
        self._min_rms = min_rms
        self._snr_factor = snr_factor
        self._prefill: deque[Any] = deque(maxlen=max(0, prefill_chunks))
        self._silence_endpoint_samples = int(silence_endpoint_s * SAMPLE_RATE)
        self._min_speech_samples = int(min_speech_s * SAMPLE_RATE)
        self._max_utterance_samples = int(max_utterance_s * SAMPLE_RATE)
        self._partial_interval_s = partial_interval_s
        self._partial_min_samples = int(partial_min_audio_s * SAMPLE_RATE)

        self._noise_floor = min_rms * 0.5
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

    def _concat_buffer(self) -> Any:
        import numpy as np

        return np.concatenate(self._chunks) if len(self._chunks) > 1 else self._chunks[0]

    def _flush_buffer(self, *, split_at_pause: bool = False) -> str:
        if self._speech_samples < self._min_speech_samples or not self._chunks:
            self._reset_utterance()
            return ""
        waveform = self._concat_buffer()
        remainder = None
        if split_at_pause and len(waveform) > _MIN_BISECT_SAMPLES:
            cut = find_quietest_split(waveform, start_ratio=0.55, end_ratio=0.92)
            remainder = waveform[cut:]
            waveform = waveform[:cut]

        self._reset_utterance()
        if remainder is not None and len(remainder) >= _MIN_DECODE_SAMPLES:
            self._chunks.append(remainder)
            self._buffered_samples = len(remainder)
            self._speech_samples = len(remainder)

        if len(waveform) < _MIN_DECODE_SAMPLES:
            return ""
        return transcribe_with_bisection(self._transcribe_fn, waveform)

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
        threshold = max(self._min_rms, self._noise_floor * self._snr_factor)
        is_speech = rms >= threshold

        if is_speech:
            if self._speech_samples == 0 and self._prefill:
                for pre in self._prefill:
                    self._chunks.append(pre)
                    self._buffered_samples += len(pre)
                self._prefill.clear()
            self._speech_samples += samples.size
            self._trailing_silence_samples = 0
        else:
            # Track quiet ambient floor only on non-speech frames.
            self._noise_floor = (
                1.0 - _DEFAULT_NOISE_ALPHA
            ) * self._noise_floor + _DEFAULT_NOISE_ALPHA * rms
            if self._speech_samples > 0:
                self._trailing_silence_samples += samples.size
            else:
                self._prefill.append(samples)
                return DictationUpdate(partial="")

        self._chunks.append(samples)
        self._buffered_samples += samples.size

        if self._buffered_samples >= self._max_utterance_samples:
            finalized = self._flush_buffer(split_at_pause=True)
            return DictationUpdate(partial="", finalized=finalized or None)

        if self._trailing_silence_samples >= self._silence_endpoint_samples:
            finalized = self._flush_buffer(split_at_pause=False)
            return DictationUpdate(partial="", finalized=finalized or None)

        now = time.monotonic()
        if (
            self._speech_samples >= self._partial_min_samples
            and now - self._last_partial_at >= self._partial_interval_s
        ):
            waveform = self._concat_buffer()
            self._last_partial = transcribe_with_bisection(self._transcribe_fn, waveform)
            self._last_partial_at = now

        return DictationUpdate(partial=self._last_partial)

    def finish(self) -> str:
        """Flush any remaining buffered speech and return the final tail utterance."""
        if self._closed:
            return ""
        return self._flush_buffer(split_at_pause=False)

    def close(self) -> None:
        """Release buffered audio idempotently."""
        self._closed = True
        self._prefill.clear()
        self._reset_utterance()
