"""Native GGUF dictation engine backed by ``transcribe.cpp`` via ``ctypes``.

Calls the ``libtranscribe`` C ABI directly from Python with zero Node.js
or extra Python package dependencies beyond ``numpy``. Supports all
GGUF ASR model families handled by ``transcribe.cpp`` (Cohere Transcribe
2 / 2 Nano, Whisper, Parakeet, Moonshine, SenseVoice, Canary, Voxtral,
GigaAM, etc.) with mmap loading (~0.1s), automatic GPU/Metal/CUDA/Vulkan
acceleration with CPU fallback, and T3Code-style core budgeting.
"""

from __future__ import annotations

import concurrent.futures
import ctypes
import ctypes.util
import importlib.util
import logging
import os
import queue
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from omnigent.server.dictation import (
    MODEL_DIR_ENV,
    REASON_EXTRA_NOT_INSTALLED,
    REASON_MODELS_MISSING,
)
from omnigent.server.dictation_cohere import (
    COHERE_LANGUAGE_ENV,
    COHERE_TRANSCRIPT_MODE_ENV,
    resolve_worker_topology,
)
from omnigent.server.dictation_segmenter import SpeechSegmenterStream

_logger = logging.getLogger(__name__)

TRANSCRIBE_LIBRARY_ENV = "OMNIGENT_TRANSCRIBE_LIBRARY"
GGUF_BACKEND_ENV = "OMNIGENT_DICTATION_GGUF_BACKEND"

_TRANSCRIBE_OK = 0
_TRANSCRIBE_TIMESTAMPS_NONE = 0
_TRANSCRIBE_STYLE_DEFAULT = 0
_TRANSCRIBE_STYLE_VERBATIM = 1
_TRANSCRIBE_STYLE_CLEAN = 2

_BACKEND_CODES: dict[str, int] = {
    "auto": 0,
    "cpu": 1,
    "metal": 2,
    "vulkan": 3,
    "cpu_accel": 4,
    "cuda": 5,
    "rocm": 6,
}


class _ModelLoadParams(ctypes.Structure):
    _fields_ = [
        ("struct_size", ctypes.c_uint64),
        ("backend", ctypes.c_int),
        ("device", ctypes.c_void_p),
        ("no_mmap", ctypes.c_bool),
        ("metadata_only", ctypes.c_bool),
    ]


class _SessionParams(ctypes.Structure):
    _fields_ = [
        ("struct_size", ctypes.c_uint64),
        ("n_threads", ctypes.c_int),
        ("kv_type", ctypes.c_int),
        ("n_ctx", ctypes.c_int32),
    ]


class _RunParams(ctypes.Structure):
    _fields_ = [
        ("struct_size", ctypes.c_uint64),
        ("task", ctypes.c_int),
        ("timestamps", ctypes.c_int),
        ("pnc", ctypes.c_int),
        ("itn", ctypes.c_int),
        ("diarize", ctypes.c_int),
        ("language", ctypes.c_char_p),
        ("target_language", ctypes.c_char_p),
        ("keep_special_tags", ctypes.c_bool),
        ("family", ctypes.c_void_p),
        ("spec_k_drafts", ctypes.c_int32),
        ("vocabulary", ctypes.c_void_p),
        ("n_vocabulary", ctypes.c_int32),
        ("prompt", ctypes.c_char_p),
        ("prefix", ctypes.c_char_p),
        ("transcript_style", ctypes.c_int),
    ]


def _default_library_filename() -> str:
    if sys.platform == "win32":
        return "transcribe.dll"
    if sys.platform == "darwin":
        return "libtranscribe.dylib"
    return "libtranscribe.so"


def find_transcribe_library() -> Path | None:
    """Locate ``libtranscribe.{so,dylib,dll}`` without loading it."""
    override = os.environ.get(TRANSCRIBE_LIBRARY_ENV, "").strip()
    if override:
        path = Path(override).expanduser()
        return path if path.is_file() else None

    lib_name = _default_library_filename()
    local_candidate = (Path.home() / ".omnigent" / "lib" / lib_name).expanduser()
    if local_candidate.is_file():
        return local_candidate

    found = ctypes.util.find_library("transcribe")
    if found:
        found_path = Path(found)
        return found_path if found_path.is_file() else Path(found)
    return None


def find_gguf_model(model_path: Path) -> Path | None:
    """Resolve a ``.gguf`` file from a file path or model directory."""
    if model_path.is_file() and model_path.suffix.lower() == ".gguf":
        return model_path
    if not model_path.is_dir():
        return None
    candidates = sorted(model_path.glob("*.gguf"))
    if not candidates:
        return None
    for candidate in candidates:
        if "cohere" in candidate.name.lower():
            return candidate
    return candidates[0]


def gguf_available(model_path: Path | None = None) -> tuple[bool, str | None]:
    """Availability probe for the ``transcribe.cpp`` GGUF backend (loads nothing)."""
    if importlib.util.find_spec("numpy") is None or find_transcribe_library() is None:
        return False, REASON_EXTRA_NOT_INSTALLED
    target = model_path
    if target is None:
        override = os.environ.get(MODEL_DIR_ENV, "").strip()
        target = (
            Path(override).expanduser()
            if override
            else (Path.home() / ".omnigent" / "models" / "dictation" / "cohere").expanduser()
        )
    if find_gguf_model(target) is None:
        return False, REASON_MODELS_MISSING
    return True, None


def _bind_library(library_path: Path) -> ctypes.CDLL:
    lib = ctypes.CDLL(str(library_path))
    lib.transcribe_status_string.argtypes = [ctypes.c_int]
    lib.transcribe_status_string.restype = ctypes.c_char_p
    lib.transcribe_init_backends_default.argtypes = []
    lib.transcribe_init_backends_default.restype = ctypes.c_int

    lib.transcribe_model_load_params_init.argtypes = [ctypes.POINTER(_ModelLoadParams)]
    lib.transcribe_model_load_params_init.restype = None
    lib.transcribe_model_load_file.argtypes = [
        ctypes.c_char_p,
        ctypes.POINTER(_ModelLoadParams),
        ctypes.POINTER(ctypes.c_void_p),
    ]
    lib.transcribe_model_load_file.restype = ctypes.c_int
    lib.transcribe_model_free.argtypes = [ctypes.c_void_p]
    lib.transcribe_model_free.restype = None
    lib.transcribe_model_backend.argtypes = [ctypes.c_void_p]
    lib.transcribe_model_backend.restype = ctypes.c_char_p

    lib.transcribe_session_params_init.argtypes = [ctypes.POINTER(_SessionParams)]
    lib.transcribe_session_params_init.restype = None
    lib.transcribe_session_init.argtypes = [
        ctypes.c_void_p,
        ctypes.POINTER(_SessionParams),
        ctypes.POINTER(ctypes.c_void_p),
    ]
    lib.transcribe_session_init.restype = ctypes.c_int
    lib.transcribe_session_free.argtypes = [ctypes.c_void_p]
    lib.transcribe_session_free.restype = None

    lib.transcribe_run_params_init.argtypes = [ctypes.POINTER(_RunParams)]
    lib.transcribe_run_params_init.restype = None
    lib.transcribe_run.argtypes = [
        ctypes.c_void_p,
        ctypes.POINTER(ctypes.c_float),
        ctypes.c_int,
        ctypes.POINTER(_RunParams),
    ]
    lib.transcribe_run.restype = ctypes.c_int
    lib.transcribe_full_text.argtypes = [ctypes.c_void_p]
    lib.transcribe_full_text.restype = ctypes.c_char_p
    return lib


def _check_status(lib: ctypes.CDLL, status: int, op: str) -> None:
    if status != _TRANSCRIBE_OK:
        msg_bytes = lib.transcribe_status_string(status)
        detail = msg_bytes.decode("utf-8", errors="replace") if msg_bytes else str(status)
        raise RuntimeError(f"transcribe.cpp {op} failed ({status}): {detail}")


def _resolve_gguf_threads() -> int:
    """Resolve GGUF thread count (defaults to ``min(cores, 8)``, overridable via env)."""
    cores = max(1, os.cpu_count() or 1)
    if os.environ.get("OMNIGENT_DICTATION_THREADS", "").strip():
        return resolve_worker_topology(cpu_count=cores, has_accelerator=True).intra_op_threads
    return min(cores, 8)


class GgufDictationEngine:
    """Native GGUF dictation engine calling ``transcribe.cpp`` via ``ctypes``."""

    def __init__(
        self,
        model_path: Path,
        *,
        library_path: Path | None = None,
        language: str | None = None,
        transcript_mode: str | None = None,
        backend: str | None = None,
        workers: Sequence[Any] | None = None,
    ) -> None:
        """Load the GGUF model via mmap and open a reusable session pool."""
        self._lib: ctypes.CDLL | None = None
        self._model: ctypes.c_void_p | None = None
        self._sessions: list[ctypes.c_void_p] = []
        self._pool: queue.Queue[Any] = queue.Queue()

        if workers is not None:
            worker_list = list(workers)
            if not worker_list:
                raise ValueError("workers must not be empty")
            for worker in worker_list:
                self._pool.put(worker)
            self.worker_count = len(worker_list)
            self.backend = "custom"
            return

        gguf_file = find_gguf_model(model_path)
        if gguf_file is None:
            raise RuntimeError(f"no GGUF dictation model found in {model_path}")
        lib_file = library_path or find_transcribe_library()
        if lib_file is None:
            raise RuntimeError(f"dictation unavailable: {REASON_EXTRA_NOT_INSTALLED}")

        lib = _bind_library(lib_file)
        self._lib = lib
        lib.transcribe_init_backends_default()

        resolved_backend = (
            backend if backend is not None else os.environ.get(GGUF_BACKEND_ENV, "auto")
        ).strip().lower() or "auto"
        backend_code = _BACKEND_CODES.get(resolved_backend, 0)

        load_params = _ModelLoadParams()
        lib.transcribe_model_load_params_init(ctypes.byref(load_params))
        load_params.backend = backend_code
        model_handle = ctypes.c_void_p()
        status = lib.transcribe_model_load_file(
            str(gguf_file).encode("utf-8"),
            ctypes.byref(load_params),
            ctypes.byref(model_handle),
        )
        if status != _TRANSCRIBE_OK and backend_code == _BACKEND_CODES["auto"]:
            _logger.warning("transcribe.cpp auto backend failed (%d); falling back to CPU", status)
            load_params.backend = _BACKEND_CODES["cpu"]
            status = lib.transcribe_model_load_file(
                str(gguf_file).encode("utf-8"),
                ctypes.byref(load_params),
                ctypes.byref(model_handle),
            )
        _check_status(lib, status, "model_load_file")
        self._model = model_handle

        backend_bytes = lib.transcribe_model_backend(model_handle)
        self.backend = backend_bytes.decode("utf-8", errors="replace") if backend_bytes else "cpu"

        self._language = (
            language if language is not None else os.environ.get(COHERE_LANGUAGE_ENV, "auto")
        ).strip() or "auto"
        mode = (
            transcript_mode
            if transcript_mode is not None
            else os.environ.get(COHERE_TRANSCRIPT_MODE_ENV, "verbatim")
        ).strip().lower() or "verbatim"
        self._style = (
            _TRANSCRIBE_STYLE_CLEAN
            if mode == "clean"
            else _TRANSCRIBE_STYLE_VERBATIM
            if mode == "verbatim"
            else _TRANSCRIBE_STYLE_DEFAULT
        )

        n_threads = _resolve_gguf_threads()
        sess_params = _SessionParams()
        lib.transcribe_session_params_init(ctypes.byref(sess_params))
        sess_params.n_threads = n_threads
        sess_handle = ctypes.c_void_p()
        _check_status(
            lib,
            lib.transcribe_session_init(
                model_handle, ctypes.byref(sess_params), ctypes.byref(sess_handle)
            ),
            "session_init",
        )
        self._sessions.append(sess_handle)
        self._pool.put(sess_handle)
        self.worker_count = 1
        _logger.info(
            "Loaded GGUF dictation model %s via transcribe.cpp (backend=%s, threads=%d, lang=%s)",
            gguf_file.name,
            self.backend,
            n_threads,
            self._language,
        )

    def transcribe_samples(self, samples: Any) -> str:
        """Transcribe a 16 kHz mono float32 waveform via ``transcribe_run``."""
        import numpy as np

        slot = self._pool.get()
        try:
            if hasattr(slot, "transcribe_samples"):
                return slot.transcribe_samples(samples)
            assert self._lib is not None
            audio = np.ascontiguousarray(samples, dtype=np.float32)
            if audio.ndim > 1:
                audio = np.ascontiguousarray(audio.mean(axis=1), dtype=np.float32)
            run_params = _RunParams()
            self._lib.transcribe_run_params_init(ctypes.byref(run_params))
            run_params.timestamps = _TRANSCRIBE_TIMESTAMPS_NONE
            run_params.transcript_style = self._style
            lang_bytes = self._language.encode("utf-8")
            run_params.language = lang_bytes
            float_ptr = audio.ctypes.data_as(ctypes.POINTER(ctypes.c_float))
            _check_status(
                self._lib,
                self._lib.transcribe_run(
                    slot, float_ptr, int(audio.size), ctypes.byref(run_params)
                ),
                "run",
            )
            raw = self._lib.transcribe_full_text(slot)
            return raw.decode("utf-8", errors="replace").strip() if raw else ""
        finally:
            self._pool.put(slot)

    def transcribe_batch(self, clips: Sequence[Any]) -> list[str]:
        """Transcribe multiple audio clips across available worker slots."""
        if not clips:
            return []
        if self.worker_count <= 1 or len(clips) == 1:
            return [self.transcribe_samples(clip) for clip in clips]
        with concurrent.futures.ThreadPoolExecutor(max_workers=self.worker_count) as executor:
            return list(executor.map(self.transcribe_samples, clips))

    def create_stream(self) -> SpeechSegmenterStream:
        """Open a per-connection dictation stream backed by ``transcribe.cpp``."""
        return SpeechSegmenterStream(self.transcribe_samples)

    def close(self) -> None:
        """Free native sessions and model handles idempotently."""
        if self._lib is None:
            return
        for sess in self._sessions:
            self._lib.transcribe_session_free(sess)
        self._sessions.clear()
        if self._model is not None:
            self._lib.transcribe_model_free(self._model)
            self._model = None

    def __del__(self) -> None:
        self.close()
