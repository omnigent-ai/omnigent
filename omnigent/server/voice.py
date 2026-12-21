"""Provider-neutral voice configuration, capabilities, and settings normalization.

Implements the configuration, capability discovery, TLS verification, and
settings normalization layers described in ``designs/provider-neutral-voice.md``.

Credential storage/resolution lives in :mod:`omnigent.server.voice_credentials`
and speech-safe text sanitization lives in :mod:`omnigent.server.voice_sanitize`.
"""

from __future__ import annotations

import functools
import logging
import math
import os
import re
import ssl
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlparse

import certifi

from omnigent.models.model_fallbacks import (
    ELEVENLABS_VOICE_CATALOG,
    ELEVENLABS_VOICE_SYNTHESIS,
    ELEVENLABS_VOICE_TRANSCRIPTION,
    OPENAI_VOICE_CATALOG,
    OPENAI_VOICE_LIVE,
    OPENAI_VOICE_LIVE_TRANSCRIPTION,
    OPENAI_VOICE_SYNTHESIS,
    OPENAI_VOICE_TRANSCRIPTION,
    OPENAI_VOICE_TRANSCRIPTION_MANUAL_ONLY,
)
from omnigent.server.dictation import (
    ENGINE_FAKE,
    ENGINE_REMOTE,
    ENGINE_SHERPA,
    _selected_engine_name,
    get_engine_availability_by_name,
)
from omnigent.server.voice_credentials import (
    REASON_CREDENTIAL_UNAVAILABLE as REASON_CREDENTIAL_UNAVAILABLE,
)
from omnigent.server.voice_credentials import (
    VOICE_SECRET_NAMES as VOICE_SECRET_NAMES,
)
from omnigent.server.voice_credentials import (
    CredentialResolution as CredentialResolution,
)
from omnigent.server.voice_credentials import (
    _load_stored_voice_secret as _load_stored_voice_secret,
)
from omnigent.server.voice_credentials import (
    _resolve_secret_with_source as _resolve_secret_with_source,
)
from omnigent.server.voice_credentials import (
    delete_voice_credential as delete_voice_credential,
)
from omnigent.server.voice_credentials import (
    has_stored_voice_secret,
    resolve_secret_with_status,
)
from omnigent.server.voice_credentials import (
    store_voice_credential as store_voice_credential,
)
from omnigent.server.voice_sanitize import (
    TRUNCATION_NOTICE as TRUNCATION_NOTICE,
)
from omnigent.server.voice_sanitize import (
    sanitize_for_voice_context as sanitize_for_voice_context,
)
from omnigent.server.voice_sanitize import (
    sanitize_text_for_speech as sanitize_text_for_speech,
)
from omnigent.server.voice_sanitize import (
    wrap_untrusted_voice_data as wrap_untrusted_voice_data,
)

_logger = logging.getLogger(__name__)

# Built-in provider IDs.
PROVIDER_AUTO = "auto"
PROVIDER_BROWSER = "browser"
PROVIDER_SHERPA = ENGINE_SHERPA
PROVIDER_REMOTE = ENGINE_REMOTE
PROVIDER_OPENAI = "openai"
PROVIDER_OPENAI_LIVE = "openai-live"
PROVIDER_ELEVENLABS = "elevenlabs"
PROVIDER_CASCADED = "cascaded"
PROVIDER_FAKE = ENGINE_FAKE
CLOUD_PROVIDERS = frozenset({PROVIDER_OPENAI, PROVIDER_ELEVENLABS})

# Stable machine-readable unavailability reasons (supplementing dictation.py).
REASON_VOICE_DISABLED = "voice_disabled"
REASON_CLOUD_DISABLED = "cloud_disabled"
REASON_PROVIDER_DISABLED = "provider_disabled"
REASON_API_KEY_MISSING = "api_key_missing"
REASON_UNSUPPORTED_PROVIDER = "unsupported_provider"

# Environment variables.
ALLOW_CLOUD_ENV = "OMNIGENT_VOICE_ALLOW_CLOUD"
ALLOW_CUSTOM_CLOUD_ENV = "OMNIGENT_VOICE_ALLOW_CUSTOM_CLOUD"
ALLOW_LIVE_AUTO_DISPATCH_ENV = "OMNIGENT_VOICE_ALLOW_LIVE_AUTO_DISPATCH"
LIVE_CONTEXT_MODE_ENV = "OMNIGENT_VOICE_LIVE_CONTEXT_MODE"
OPENAI_API_KEY_ENV = "OPENAI_API_KEY"
OPENAI_VOICE_API_KEY_ENV = "OMNIGENT_VOICE_OPENAI_API_KEY"
OPENAI_STT_MODEL_ENV = "OMNIGENT_VOICE_OPENAI_STT_MODEL"
OPENAI_TTS_MODEL_ENV = "OMNIGENT_VOICE_OPENAI_TTS_MODEL"
OPENAI_TTS_VOICE_ENV = "OMNIGENT_VOICE_OPENAI_TTS_VOICE"
OPENAI_LIVE_MODEL_ENV = "OMNIGENT_VOICE_OPENAI_LIVE_MODEL"
OPENAI_LIVE_TRANSCRIPTION_MODEL_ENV = "OMNIGENT_VOICE_OPENAI_LIVE_TRANSCRIPTION_MODEL"
OPENAI_LIVE_TURN_DETECTION_ENV = "OMNIGENT_VOICE_OPENAI_LIVE_TURN_DETECTION"
OPENAI_LIVE_VAD_EAGERNESS_ENV = "OMNIGENT_VOICE_OPENAI_LIVE_VAD_EAGERNESS"

ELEVENLABS_API_KEY_ENV = "ELEVENLABS_API_KEY"
ELEVENLABS_VOICE_API_KEY_ENV = "OMNIGENT_VOICE_ELEVENLABS_API_KEY"
ELEVENLABS_STT_MODEL_ENV = "OMNIGENT_VOICE_ELEVENLABS_STT_MODEL"
ELEVENLABS_TTS_MODEL_ENV = "OMNIGENT_VOICE_ELEVENLABS_TTS_MODEL"
ELEVENLABS_TTS_VOICE_ENV = "OMNIGENT_VOICE_ELEVENLABS_TTS_VOICE"

DEFAULT_OPENAI_BASE_URL = "https://api.openai.com"
DEFAULT_ELEVENLABS_BASE_URL = "https://api.elevenlabs.io"

DEFAULT_OPENAI_STT_MODELS = OPENAI_VOICE_TRANSCRIPTION.model_ids
OPENAI_MANUAL_ONLY_STT_MODELS = frozenset(OPENAI_VOICE_TRANSCRIPTION_MANUAL_ONLY.model_ids)
OPENAI_LIVE_TRANSCRIPTION_MODEL = OPENAI_VOICE_TRANSCRIPTION_MANUAL_ONLY.model_ids[0]
DEFAULT_OPENAI_TTS_MODELS = OPENAI_VOICE_SYNTHESIS.model_ids
DEFAULT_OPENAI_LIVE_MODELS = OPENAI_VOICE_LIVE.model_ids
DEFAULT_OPENAI_LIVE_TRANSCRIPTION_MODEL = OPENAI_VOICE_LIVE_TRANSCRIPTION.model_ids[0]
DEFAULT_OPENAI_VOICES = OPENAI_VOICE_CATALOG.voices

DEFAULT_ELEVENLABS_STT_MODELS = ELEVENLABS_VOICE_TRANSCRIPTION.model_ids
DEFAULT_ELEVENLABS_TTS_MODELS = ELEVENLABS_VOICE_SYNTHESIS.model_ids
DEFAULT_ELEVENLABS_VOICES = ELEVENLABS_VOICE_CATALOG.voices

DEFAULT_VOICE_PROFILE = "local"

MAX_KEYTERMS = 50
MAX_CONVERSATION_INSTRUCTIONS_CHARS = 500
MAX_KEYTERM_CHARS = 64
MAX_LANGUAGE_CHARS = 24
MAX_TTS_INPUT_CHARS = 12_000
MAX_TTS_SPEECH_CHARS = 4_096
MIN_TTS_SPEED = 0.5
MAX_TTS_SPEED = 2.0
DEFAULT_TTS_SPEED = 1.0
VALID_TURN_DETECTION_MODES = frozenset({"server_vad", "manual"})
VALID_CONVERSATION_MODES = frozenset({"cascaded", "live"})
VALID_CONVERSATION_TURN_MODES = frozenset({"manual", "silence"})
VALID_CONVERSATION_LIVE_DISPATCH_MODES = frozenset({"confirm", "auto"})
DEFAULT_LIVE_CONTEXT_MODE = "sanitized"
VALID_LIVE_CONTEXT_MODES = frozenset({"sanitized", "metadata_only"})
DEFAULT_LIVE_TURN_DETECTION = "server_vad"
VALID_LIVE_TURN_DETECTION_MODES = frozenset({"server_vad", "semantic_vad"})
DEFAULT_LIVE_VAD_EAGERNESS = "auto"
VALID_LIVE_VAD_EAGERNESS_MODES = frozenset({"low", "medium", "high", "auto"})
DEFAULT_LIVE_TRUNCATION_RETENTION_RATIO = 0.8
MIN_LIVE_TRUNCATION_RETENTION_RATIO = 0.1
MAX_LIVE_TRUNCATION_RETENTION_RATIO = 1.0

_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9._:/-]{1,128}$")
_SAFE_VOICE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_SAFE_LANGUAGE_RE = re.compile(r"^[A-Za-z]{2,3}(?:-[A-Za-z0-9]{2,8})*$")


def _enabled(value: object) -> bool:
    return value is True or (
        isinstance(value, str) and value.strip().lower() in {"1", "true", "yes", "on"}
    )


def validate_provider_url(url: str, *, allow_ws: bool = False) -> str:
    cleaned = url.strip().rstrip("/")
    parsed = urlparse(cleaned)
    if not parsed.hostname or parsed.scheme not in ({"https", "wss"} if allow_ws else {"https"}):
        raise ValueError("Voice provider URLs require TLS.")
    return cleaned


def to_websocket_base_url(base_url: str) -> str:
    return validate_provider_url(base_url, allow_ws=True).replace("https://", "wss://", 1)


@functools.lru_cache(maxsize=4)
def _ssl_context_for_cafile(cafile: str) -> ssl.SSLContext:
    return ssl.create_default_context(cafile=cafile)


def build_tls_ssl_context(url: str) -> ssl.SSLContext:
    validate_provider_url(url, allow_ws=True)
    return _ssl_context_for_cafile(certifi.where())


@dataclass(frozen=True)
class VoiceOption:
    """Selectable TTS voice identifier and display label."""

    id: str
    label: str

    def to_dict(self) -> dict[str, str]:
        return {"id": self.id, "label": self.label}


@dataclass(frozen=True)
class CloudProviderConfig:
    """Server-side configuration for one cloud voice provider.

    ``*_models`` and ``voices`` act as suggested UI presets unless the server admin
    explicitly pins them in server config (``*_pinned=True``). Unpinned providers
    validate identifier syntax and pass novel upstream model/voice IDs through so
    new upstream releases work without a code change.
    """

    provider_id: str
    enabled: bool
    api_key_ref: str | None
    env_vars: tuple[str, ...]
    base_url: str
    stt_models: tuple[str, ...]
    default_stt_model: str
    tts_models: tuple[str, ...]
    default_tts_model: str
    voices: tuple[VoiceOption, ...]
    default_voice: str
    live_models: tuple[str, ...] = ()
    default_live_model: str | None = None
    live_transcription_model: str | None = None
    live_turn_detection: str = DEFAULT_LIVE_TURN_DETECTION
    live_vad_eagerness: str = DEFAULT_LIVE_VAD_EAGERNESS
    live_truncation_retention_ratio: float | None = DEFAULT_LIVE_TRUNCATION_RETENTION_RATIO
    stt_models_pinned: bool = False
    tts_models_pinned: bool = False
    live_models_pinned: bool = False
    voices_pinned: bool = False
    manual_only_stt_models: tuple[str, ...] = ()
    enable_logging: bool | None = None
    timeout_s: float = 15.0

    def effective_live_transcription_model(self) -> str:
        """Return a server_vad-compatible input transcription model for Realtime sessions."""
        if self.live_transcription_model and not is_openai_manual_only_stt_model(
            self.live_transcription_model, prefixes=self.manual_only_stt_models
        ):
            return self.live_transcription_model
        if not is_openai_manual_only_stt_model(
            self.default_stt_model, prefixes=self.manual_only_stt_models
        ):
            return self.default_stt_model
        return DEFAULT_OPENAI_LIVE_TRANSCRIPTION_MODEL

    def allows_stt_model(self, model: str) -> bool:
        if not is_valid_model_id(model):
            return False
        return not self.stt_models_pinned or model in self.stt_models

    def allows_tts_model(self, model: str) -> bool:
        if not is_valid_model_id(model):
            return False
        return not self.tts_models_pinned or model in self.tts_models

    def allows_live_model(self, model: str) -> bool:
        if not is_valid_model_id(model):
            return False
        return not self.live_models_pinned or model in self.live_models

    def allows_voice(self, voice: str) -> bool:
        if not is_valid_voice_id(voice):
            return False
        if not self.voices_pinned:
            return True
        return voice in {v.id for v in self.voices}

    @property
    def secret_name(self) -> str | None:
        return VOICE_SECRET_NAMES.get(self.provider_id)

    @property
    def config_owns_stored_key(self) -> bool:
        return self.api_key_ref is not None and self.api_key_ref == f"keychain:{self.secret_name}"

    def credential_resolution(self) -> CredentialResolution:
        return resolve_secret_with_status(
            api_key_ref=self.api_key_ref, secret_name=self.secret_name, env_vars=self.env_vars
        )

    def credential(self) -> tuple[str | None, str]:
        res = self.credential_resolution()
        return res.value, res.source

    def resolve_api_key(self) -> str | None:
        return self.credential_resolution().value

    def disabled_reason(self, *, voice_enabled: bool, allow_cloud: bool) -> str | None:
        if not voice_enabled:
            return REASON_VOICE_DISABLED
        if not allow_cloud:
            return REASON_CLOUD_DISABLED
        if not self.enabled:
            return REASON_PROVIDER_DISABLED
        return None


@dataclass(frozen=True)
class VoiceRoleSpec:
    """Provider settings for one role (transcription or synthesis) inside a profile."""

    provider: str
    model: str | None = None
    voice: str | None = None
    language: str | None = None
    keyterms: tuple[str, ...] = ()
    speed: float | None = None
    turn_detection: str | None = None
    enable_logging: bool | None = None

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {"provider": self.provider}
        if self.model is not None:
            payload["model"] = self.model
        if self.voice is not None:
            payload["voice"] = self.voice
        if self.language is not None:
            payload["language"] = self.language
        if self.keyterms:
            payload["keyterms"] = list(self.keyterms)
        if self.speed is not None:
            payload["speed"] = self.speed
        if self.turn_detection is not None:
            payload["turn_detection"] = self.turn_detection
        return payload


@dataclass(frozen=True)
class VoiceProfileSpec:
    """Named server-authorized voice profile combining independent roles."""

    id: str
    label: str
    transcription: VoiceRoleSpec | None = None
    synthesis: VoiceRoleSpec | None = None
    conversation: VoiceRoleSpec | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "label": self.label,
            "transcription": self.transcription.to_dict() if self.transcription else None,
            "synthesis": self.synthesis.to_dict() if self.synthesis else None,
            "conversation": self.conversation.to_dict() if self.conversation else None,
        }


@dataclass(frozen=True)
class VoiceServerConfig:
    """Resolved server-side voice configuration (non-secret settings + secret refs)."""

    enabled: bool = True
    allow_cloud: bool = True
    allow_custom_cloud: bool = False
    allow_live_auto_dispatch: bool | None = None
    live_context_mode: str = DEFAULT_LIVE_CONTEXT_MODE
    default_profile: str = DEFAULT_VOICE_PROFILE
    profiles: dict[str, VoiceProfileSpec] = field(default_factory=dict)
    openai: CloudProviderConfig | None = None
    elevenlabs: CloudProviderConfig | None = None

    def custom_cloud_allowed(self, single_user: bool) -> bool:
        return self.enabled and self.allow_cloud and (single_user or self.allow_custom_cloud)

    def live_auto_dispatch_allowed(self, *, single_user: bool) -> bool:
        if self.allow_live_auto_dispatch is not None:
            return bool(self.allow_live_auto_dispatch)
        return bool(single_user)

    def cloud_provider(self, name: str) -> CloudProviderConfig | None:
        return {PROVIDER_OPENAI: self.openai, PROVIDER_ELEVENLABS: self.elevenlabs}.get(name)

    def is_cloud_provider(self, name: str) -> bool:
        return self.cloud_provider(name) is not None


def is_valid_model_id(model: str) -> bool:
    """Validate upstream model identifier syntax without pinning a closed catalog."""
    cleaned = model.strip()
    return bool(cleaned and ".." not in cleaned and _SAFE_ID_RE.match(cleaned))


def is_valid_voice_id(voice: str) -> bool:
    """Validate upstream voice identifier syntax (safe for URL path & JSON payloads)."""
    cleaned = voice.strip()
    return bool(cleaned and _SAFE_VOICE_ID_RE.match(cleaned))


def is_openai_manual_only_stt_model(
    model: str | None,
    *,
    prefixes: Iterable[str] = OPENAI_MANUAL_ONLY_STT_MODELS,
) -> bool:
    """Return whether an OpenAI STT model matches a manual-commit-only family prefix."""
    if not model:
        return False
    normalized = model.strip().lower()
    for prefix in prefixes:
        cleaned_prefix = prefix.strip().lower()
        if not cleaned_prefix:
            continue
        if normalized == cleaned_prefix or normalized.startswith(f"{cleaned_prefix}-"):
            return True
    return False


def _coerce_model_ids(raw: Any, fallback: tuple[str, ...], *, context: str) -> tuple[str, ...]:
    if not isinstance(raw, list):
        return fallback
    items: list[str] = []
    seen: set[str] = set()
    for item in raw:
        if not isinstance(item, str) or not is_valid_model_id(item):
            _logger.warning("ignoring invalid voice model id in %s: %r", context, item)
            continue
        cleaned = item.strip()
        if cleaned not in seen:
            seen.add(cleaned)
            items.append(cleaned)
    return tuple(items) or fallback


def _coerce_voices(
    raw: Any, fallback: tuple[tuple[str, str], ...], *, context: str = "voices"
) -> tuple[VoiceOption, ...]:
    if isinstance(raw, list):
        parsed: list[VoiceOption] = []
        seen: set[str] = set()
        for entry in raw:
            if isinstance(entry, str) and entry.strip():
                vid = entry.strip()
                if not is_valid_voice_id(vid):
                    _logger.warning("ignoring invalid voice id in %s: %r", context, entry)
                    continue
                if vid not in seen:
                    seen.add(vid)
                    parsed.append(VoiceOption(id=vid, label=vid))
            elif isinstance(entry, Mapping):
                vid = str(entry.get("id", "")).strip()
                label = str(entry.get("label", "")).strip() or vid
                if not is_valid_voice_id(vid):
                    _logger.warning("ignoring invalid voice entry in %s: %r", context, entry)
                    continue
                if vid not in seen:
                    seen.add(vid)
                    parsed.append(VoiceOption(id=vid, label=label))
            else:
                _logger.warning("ignoring invalid voice entry in %s: %r", context, entry)
        if parsed:
            return tuple(parsed)
    return tuple(VoiceOption(id=vid, label=label) for vid, label in fallback)


def openai_wire_voice(voice: str) -> str | dict[str, str]:
    """Serialize an OpenAI Realtime voice without branching on a hardcoded built-in list.

    OpenAI custom voice IDs use the ``voice_`` prefix and require ``{"id": ...}``;
    built-in voices (including future names added upstream) pass as plain strings.
    """
    return {"id": voice} if voice.startswith("voice_") else voice


def tts_speed_bounds(provider: str) -> tuple[float, float]:
    """Return ``(min_speed, max_speed)`` for a synthesis provider."""
    minimum = 0.7 if provider == PROVIDER_ELEVENLABS else MIN_TTS_SPEED
    maximum = {PROVIDER_ELEVENLABS: 1.2, PROVIDER_OPENAI: 1.5}.get(provider, MAX_TTS_SPEED)
    return minimum, maximum


def effective_tts_speed(provider: str, speed: float) -> float:
    minimum, maximum = tts_speed_bounds(provider)
    return round(max(minimum, min(maximum, speed)), 2)


def resolve_turn_detection(
    provider: str,
    model: str,
    requested: str | None,
    *,
    manual_only_models: Iterable[str] = OPENAI_MANUAL_ONLY_STT_MODELS,
) -> str:
    if provider == PROVIDER_ELEVENLABS or (
        provider == PROVIDER_OPENAI
        and is_openai_manual_only_stt_model(model, prefixes=manual_only_models)
    ):
        if requested is not None and requested != "manual":
            raise ValueError(
                "The selected transcription provider and model require manual commits."
            )
        return "manual"
    if requested is not None and requested not in VALID_TURN_DETECTION_MODES:
        raise ValueError("Unsupported voice turn detection setting.")
    return requested or "server_vad"


def _parse_role(
    raw: Any,
    *,
    profile_logging: bool | None,
    stt_defaults: Mapping[str, tuple[str, tuple[str, ...]]] | None = None,
) -> VoiceRoleSpec | None:
    if not isinstance(raw, Mapping):
        return None
    provider = str(raw.get("provider", "")).strip().lower()
    if not provider:
        return None
    model_raw = raw.get("model")
    model: str | None = None
    if model_raw is not None:
        if not isinstance(model_raw, str) or not is_valid_model_id(model_raw):
            raise ValueError(f"Invalid voice model identifier: {model_raw!r}")
        model = model_raw.strip()
    voice_raw = raw.get("voice")
    voice: str | None = None
    if voice_raw is not None:
        if not isinstance(voice_raw, str) or not is_valid_voice_id(voice_raw):
            raise ValueError(f"Invalid voice identifier: {voice_raw!r}")
        voice = voice_raw.strip()
    language = (
        str(raw["language"]).strip()
        if isinstance(raw.get("language"), str) and raw["language"].strip()
        else None
    )
    keyterms = normalize_keyterms(raw.get("keyterms"))
    speed_raw = raw.get("speed")
    speed: float | None = None
    if isinstance(speed_raw, (int, float)) and not isinstance(speed_raw, bool):
        speed = effective_tts_speed(provider, float(speed_raw))
    turn_raw = raw.get("turn_detection")
    turn_detection = turn_raw.strip().lower() if isinstance(turn_raw, str) else None
    if "turn_detection" in raw and turn_detection not in VALID_TURN_DETECTION_MODES:
        raise ValueError("Unsupported voice turn detection setting.")
    role_logging = _enabled(raw["enable_logging"]) if "enable_logging" in raw else None
    if provider in {PROVIDER_OPENAI, PROVIDER_OPENAI_LIVE} and (
        profile_logging is False or role_logging is False
    ):
        raise ValueError("OpenAI voice does not support the enable_logging setting.")
    if stt_defaults and provider in stt_defaults:
        default_model, manual_only = stt_defaults[provider]
        turn_detection = resolve_turn_detection(
            provider,
            model or default_model,
            turn_detection,
            manual_only_models=manual_only,
        )
    return VoiceRoleSpec(
        provider=provider,
        model=model,
        voice=voice,
        language=language,
        keyterms=keyterms,
        speed=speed,
        turn_detection=turn_detection,
        enable_logging=(role_logging if role_logging is not None else profile_logging)
        if provider == PROVIDER_ELEVENLABS
        else None,
    )


def _resolve_valid_model_override(
    env_var: str, cfg_value: Any, fallback: str, *, context: str
) -> str:
    env_raw = os.environ.get(env_var, "").strip()
    if env_raw:
        if is_valid_model_id(env_raw):
            return env_raw
        _logger.warning("ignoring invalid %s model id %r", env_var, env_raw)
    if isinstance(cfg_value, str) and cfg_value.strip():
        cleaned = cfg_value.strip()
        if is_valid_model_id(cleaned):
            return cleaned
        _logger.warning("ignoring invalid %s model id %r", context, cfg_value)
    return fallback


def _resolve_valid_voice_override(
    env_var: str, cfg_value: Any, fallback: str, *, context: str
) -> str:
    env_raw = os.environ.get(env_var, "").strip()
    if env_raw:
        if is_valid_voice_id(env_raw):
            return env_raw
        _logger.warning("ignoring invalid %s voice id %r", env_var, env_raw)
    if isinstance(cfg_value, str) and cfg_value.strip():
        cleaned = cfg_value.strip()
        if is_valid_voice_id(cleaned):
            return cleaned
        _logger.warning("ignoring invalid %s voice id %r", context, cfg_value)
    return fallback


def _resolve_valid_choice_override(
    env_var: str | None,
    cfg_value: Any,
    *,
    allowed: frozenset[str],
    fallback: str,
    context: str,
) -> str:
    if env_var:
        env_raw = os.environ.get(env_var, "").strip().lower()
        if env_raw:
            if env_raw in allowed:
                return env_raw
            _logger.warning("ignoring invalid %s value %r", env_var, env_raw)
    if isinstance(cfg_value, str) and cfg_value.strip():
        cleaned = cfg_value.strip().lower()
        if cleaned in allowed:
            return cleaned
        _logger.warning("ignoring invalid %s value %r", context, cfg_value)
    elif cfg_value is not None:
        _logger.warning("ignoring invalid %s value %r", context, cfg_value)
    return fallback


def _parse_cloud_provider(
    provider_id: str,
    raw: Mapping[str, Any] | None,
    *,
    env_vars: tuple[str, ...],
    default_base_url: str,
    stt_model_env: str,
    default_stt_models: tuple[str, ...],
    tts_model_env: str,
    default_tts_models: tuple[str, ...],
    tts_voice_env: str,
    default_voices: tuple[tuple[str, str], ...],
    default_manual_only_stt_models: tuple[str, ...] = (),
    live_model_env: str | None = None,
    default_live_models: tuple[str, ...] = (),
    live_transcription_model_env: str | None = None,
    default_live_transcription_model: str | None = None,
    live_turn_detection_env: str | None = None,
    live_vad_eagerness_env: str | None = None,
) -> CloudProviderConfig:
    cfg = raw if isinstance(raw, Mapping) else {}
    enabled = _enabled(cfg.get("enabled", True))
    api_key_ref_raw = cfg.get("api_key_ref")
    api_key_ref = (
        api_key_ref_raw.strip()
        if isinstance(api_key_ref_raw, str) and api_key_ref_raw.strip()
        else None
    )
    stt_models_explicit = _coerce_model_ids(
        cfg.get("stt_models"), (), context=f"{provider_id}.stt_models"
    )
    stt_models_pinned = bool(stt_models_explicit)
    stt_models = stt_models_explicit or default_stt_models
    default_stt_model = _resolve_valid_model_override(
        stt_model_env,
        cfg.get("default_stt_model"),
        stt_models[0],
        context=f"{provider_id}.default_stt_model",
    )
    if default_stt_model not in stt_models:
        stt_models = (default_stt_model, *stt_models)

    manual_only_raw = cfg.get("manual_only_stt_models")
    if isinstance(manual_only_raw, list):
        manual_only_stt_models = _coerce_model_ids(
            manual_only_raw, (), context=f"{provider_id}.manual_only_stt_models"
        )
    else:
        manual_only_stt_models = default_manual_only_stt_models

    tts_models_explicit = _coerce_model_ids(
        cfg.get("tts_models"), (), context=f"{provider_id}.tts_models"
    )
    tts_models_pinned = bool(tts_models_explicit)
    tts_models = tts_models_explicit or default_tts_models
    default_tts_model = _resolve_valid_model_override(
        tts_model_env,
        cfg.get("default_tts_model"),
        tts_models[0],
        context=f"{provider_id}.default_tts_model",
    )
    if default_tts_model not in tts_models:
        tts_models = (default_tts_model, *tts_models)

    voices_explicit = _coerce_voices(cfg.get("voices"), (), context=f"{provider_id}.voices")
    voices_pinned = bool(voices_explicit)
    voices = voices_explicit or _coerce_voices(None, default_voices)
    default_voice = _resolve_valid_voice_override(
        tts_voice_env,
        cfg.get("default_voice"),
        voices[0].id,
        context=f"{provider_id}.default_voice",
    )
    if default_voice not in {v.id for v in voices} and is_valid_voice_id(default_voice):
        voices = (VoiceOption(id=default_voice, label=default_voice), *voices)

    live_models_explicit = _coerce_model_ids(
        cfg.get("live_models"), (), context=f"{provider_id}.live_models"
    )
    live_models_pinned = bool(live_models_explicit)
    live_models = live_models_explicit or default_live_models
    default_live_model: str | None = None
    if live_models or live_model_env:
        fallback_live = live_models[0] if live_models else ""
        resolved_live = _resolve_valid_model_override(
            live_model_env or "",
            cfg.get("default_live_model"),
            fallback_live,
            context=f"{provider_id}.default_live_model",
        )
        default_live_model = resolved_live or None
        if default_live_model and default_live_model not in live_models:
            live_models = (default_live_model, *live_models)

    live_transcription_model: str | None = None
    if live_transcription_model_env or default_live_transcription_model:
        fallback_live_stt = default_live_transcription_model or (
            default_stt_model
            if not is_openai_manual_only_stt_model(
                default_stt_model, prefixes=manual_only_stt_models
            )
            else DEFAULT_OPENAI_LIVE_TRANSCRIPTION_MODEL
        )
        candidate_live_stt = _resolve_valid_model_override(
            live_transcription_model_env or "",
            cfg.get("live_transcription_model"),
            fallback_live_stt,
            context=f"{provider_id}.live_transcription_model",
        )
        if is_openai_manual_only_stt_model(candidate_live_stt, prefixes=manual_only_stt_models):
            _logger.warning(
                "ignoring manual-only %s.live_transcription_model %r; using %r",
                provider_id,
                candidate_live_stt,
                fallback_live_stt,
            )
            live_transcription_model = fallback_live_stt
        else:
            live_transcription_model = candidate_live_stt

    live_turn_detection = _resolve_valid_choice_override(
        live_turn_detection_env,
        cfg.get("live_turn_detection"),
        allowed=VALID_LIVE_TURN_DETECTION_MODES,
        fallback=DEFAULT_LIVE_TURN_DETECTION,
        context=f"{provider_id}.live_turn_detection",
    )
    live_vad_eagerness = _resolve_valid_choice_override(
        live_vad_eagerness_env,
        cfg.get("live_vad_eagerness"),
        allowed=VALID_LIVE_VAD_EAGERNESS_MODES,
        fallback=DEFAULT_LIVE_VAD_EAGERNESS,
        context=f"{provider_id}.live_vad_eagerness",
    )
    live_truncation_retention_ratio: float | None = DEFAULT_LIVE_TRUNCATION_RETENTION_RATIO
    if "live_truncation_retention_ratio" in cfg:
        ratio_raw = cfg.get("live_truncation_retention_ratio")
        if ratio_raw is None:
            live_truncation_retention_ratio = None
        elif (
            isinstance(ratio_raw, (int, float))
            and not isinstance(ratio_raw, bool)
            and math.isfinite(float(ratio_raw))
            and MIN_LIVE_TRUNCATION_RETENTION_RATIO
            <= float(ratio_raw)
            <= MAX_LIVE_TRUNCATION_RETENTION_RATIO
        ):
            live_truncation_retention_ratio = float(ratio_raw)
        else:
            _logger.warning(
                "ignoring invalid %s.live_truncation_retention_ratio %r; using %.1f",
                provider_id,
                ratio_raw,
                DEFAULT_LIVE_TRUNCATION_RETENTION_RATIO,
            )

    timeout_raw = cfg.get("timeout_s", 15.0)
    timeout_s = (
        float(timeout_raw)
        if isinstance(timeout_raw, (int, float))
        and not isinstance(timeout_raw, bool)
        and timeout_raw > 0
        else 15.0
    )

    logging_policy = _enabled(cfg["enable_logging"]) if "enable_logging" in cfg else None
    return CloudProviderConfig(
        provider_id=provider_id,
        enabled=enabled and not (provider_id == PROVIDER_OPENAI and logging_policy is False),
        api_key_ref=api_key_ref,
        env_vars=env_vars,
        base_url=default_base_url,
        stt_models=stt_models,
        default_stt_model=default_stt_model,
        tts_models=tts_models,
        default_tts_model=default_tts_model,
        voices=voices,
        default_voice=default_voice,
        live_models=live_models,
        default_live_model=default_live_model,
        live_transcription_model=live_transcription_model,
        live_turn_detection=live_turn_detection,
        live_vad_eagerness=live_vad_eagerness,
        live_truncation_retention_ratio=live_truncation_retention_ratio,
        stt_models_pinned=stt_models_pinned,
        tts_models_pinned=tts_models_pinned,
        live_models_pinned=live_models_pinned,
        voices_pinned=voices_pinned,
        manual_only_stt_models=manual_only_stt_models,
        timeout_s=min(timeout_s, 60.0),
        enable_logging=logging_policy if provider_id == PROVIDER_ELEVENLABS else None,
    )


def load_voice_config(server_config: Mapping[str, Any] | None = None) -> VoiceServerConfig:
    """Resolve the server's voice configuration from YAML config and env vars."""
    raw_voice = server_config.get("voice") if isinstance(server_config, Mapping) else None
    voice_cfg = raw_voice if isinstance(raw_voice, Mapping) else {}
    enabled = _enabled(voice_cfg.get("enabled", True))
    cloud_env = os.environ.get(ALLOW_CLOUD_ENV)
    allow_cloud = _enabled(voice_cfg.get("allow_cloud", True)) and (
        cloud_env is None or _enabled(cloud_env)
    )
    custom_cloud_env = os.environ.get(ALLOW_CUSTOM_CLOUD_ENV)
    allow_custom_cloud = (
        _enabled(custom_cloud_env)
        if custom_cloud_env is not None
        else _enabled(voice_cfg.get("allow_custom_cloud", False))
    )
    live_auto_dispatch_env = os.environ.get(ALLOW_LIVE_AUTO_DISPATCH_ENV)
    if live_auto_dispatch_env is not None and live_auto_dispatch_env.strip():
        allow_live_auto_dispatch: bool | None = _enabled(live_auto_dispatch_env)
    elif (
        "allow_live_auto_dispatch" in voice_cfg
        and voice_cfg["allow_live_auto_dispatch"] is not None
    ):
        allow_live_auto_dispatch = _enabled(voice_cfg["allow_live_auto_dispatch"])
    else:
        allow_live_auto_dispatch = None

    live_context_mode = _resolve_valid_choice_override(
        LIVE_CONTEXT_MODE_ENV,
        voice_cfg.get("live_context_mode"),
        allowed=VALID_LIVE_CONTEXT_MODES,
        fallback=DEFAULT_LIVE_CONTEXT_MODE,
        context="voice.live_context_mode",
    )

    raw_providers = voice_cfg.get("providers")
    providers_cfg = raw_providers if isinstance(raw_providers, Mapping) else {}

    openai_cfg = _parse_cloud_provider(
        PROVIDER_OPENAI,
        providers_cfg.get(PROVIDER_OPENAI),
        env_vars=(OPENAI_VOICE_API_KEY_ENV, OPENAI_API_KEY_ENV),
        default_base_url=DEFAULT_OPENAI_BASE_URL,
        stt_model_env=OPENAI_STT_MODEL_ENV,
        default_stt_models=DEFAULT_OPENAI_STT_MODELS,
        tts_model_env=OPENAI_TTS_MODEL_ENV,
        default_tts_models=DEFAULT_OPENAI_TTS_MODELS,
        tts_voice_env=OPENAI_TTS_VOICE_ENV,
        default_voices=DEFAULT_OPENAI_VOICES,
        default_manual_only_stt_models=OPENAI_VOICE_TRANSCRIPTION_MANUAL_ONLY.model_ids,
        live_model_env=OPENAI_LIVE_MODEL_ENV,
        default_live_models=DEFAULT_OPENAI_LIVE_MODELS,
        live_transcription_model_env=OPENAI_LIVE_TRANSCRIPTION_MODEL_ENV,
        default_live_transcription_model=DEFAULT_OPENAI_LIVE_TRANSCRIPTION_MODEL,
        live_turn_detection_env=OPENAI_LIVE_TURN_DETECTION_ENV,
        live_vad_eagerness_env=OPENAI_LIVE_VAD_EAGERNESS_ENV,
    )
    elevenlabs_cfg = _parse_cloud_provider(
        PROVIDER_ELEVENLABS,
        providers_cfg.get(PROVIDER_ELEVENLABS),
        env_vars=(ELEVENLABS_VOICE_API_KEY_ENV, ELEVENLABS_API_KEY_ENV),
        default_base_url=DEFAULT_ELEVENLABS_BASE_URL,
        stt_model_env=ELEVENLABS_STT_MODEL_ENV,
        default_stt_models=DEFAULT_ELEVENLABS_STT_MODELS,
        tts_model_env=ELEVENLABS_TTS_MODEL_ENV,
        default_tts_models=DEFAULT_ELEVENLABS_TTS_MODELS,
        tts_voice_env=ELEVENLABS_TTS_VOICE_ENV,
        default_voices=DEFAULT_ELEVENLABS_VOICES,
    )

    profiles: dict[str, VoiceProfileSpec] = {}
    raw_profiles = voice_cfg.get("profiles")
    if isinstance(raw_profiles, Mapping):
        stt_defaults = {
            cfg.provider_id: (cfg.default_stt_model, cfg.manual_only_stt_models)
            for cfg in (openai_cfg, elevenlabs_cfg)
        }
        for profile_id, raw_profile in raw_profiles.items():
            pid = str(profile_id).strip()
            if (
                pid == "custom"
                or not _SAFE_ID_RE.match(pid)
                or not isinstance(raw_profile, Mapping)
            ):
                _logger.warning("ignoring invalid voice profile id %r", profile_id)
                continue
            label = (
                str(raw_profile.get("label", "")).strip()
                if isinstance(raw_profile.get("label"), str)
                else ""
            ) or pid.replace("-", " ").replace("_", " ").title()
            profile_logging = (
                _enabled(raw_profile["enable_logging"])
                if "enable_logging" in raw_profile
                else None
            )
            try:
                transcription = _parse_role(
                    raw_profile.get("transcription"),
                    profile_logging=profile_logging,
                    stt_defaults=stt_defaults,
                )
                synthesis = _parse_role(
                    raw_profile.get("synthesis"), profile_logging=profile_logging
                )
                conversation = _parse_role(
                    raw_profile.get("conversation"), profile_logging=profile_logging
                )
            except ValueError as exc:
                _logger.warning("ignoring invalid voice profile %r: %s", pid, exc)
                continue
            profiles[pid] = VoiceProfileSpec(
                id=pid,
                label=label,
                transcription=transcription,
                synthesis=synthesis,
                conversation=conversation,
            )

    if DEFAULT_VOICE_PROFILE not in profiles:
        profiles[DEFAULT_VOICE_PROFILE] = VoiceProfileSpec(
            id=DEFAULT_VOICE_PROFILE,
            label="Automatic dictation / local read-aloud",
            transcription=VoiceRoleSpec(provider=PROVIDER_AUTO),
            synthesis=VoiceRoleSpec(provider=PROVIDER_BROWSER),
        )

    default_profile_raw = voice_cfg.get("default_profile")
    if isinstance(default_profile_raw, str) and default_profile_raw.strip() in profiles:
        default_profile = default_profile_raw.strip()
    else:
        if default_profile_raw is not None:
            _logger.warning(
                "ignoring unknown voice.default_profile %r; using %r",
                default_profile_raw,
                DEFAULT_VOICE_PROFILE,
            )
        default_profile = DEFAULT_VOICE_PROFILE

    return VoiceServerConfig(
        enabled=enabled,
        allow_cloud=allow_cloud,
        allow_custom_cloud=allow_custom_cloud,
        allow_live_auto_dispatch=allow_live_auto_dispatch,
        live_context_mode=live_context_mode,
        default_profile=default_profile,
        profiles=profiles,
        openai=openai_cfg,
        elevenlabs=elevenlabs_cfg,
    )


def voice_capabilities(
    server_config: Mapping[str, Any] | None = None,
    *,
    can_manage_credentials: bool = False,
    single_user: bool = False,
) -> dict[str, Any]:
    """Return a sanitized capability document safe to expose to clients.

    Never includes credentials, secret references, or internal URLs.
    """
    cfg = load_voice_config(server_config)
    selected_engine = _selected_engine_name()
    sherpa_ok, sherpa_reason = get_engine_availability_by_name(ENGINE_SHERPA)
    remote_ok, remote_reason = get_engine_availability_by_name(ENGINE_REMOTE)

    def credential_status(
        provider: CloudProviderConfig | None,
    ) -> tuple[bool, str | None, str, bool]:
        if provider is None:
            return False, REASON_PROVIDER_DISABLED, "none", False
        resolution = provider.credential_resolution()
        reason = provider.disabled_reason(voice_enabled=cfg.enabled, allow_cloud=cfg.allow_cloud)
        if not reason and not resolution.value:
            reason = (
                REASON_CREDENTIAL_UNAVAILABLE if resolution.unavailable else REASON_API_KEY_MISSING
            )
        stored = resolution.source == "keychain"
        if (
            resolution.source == "config"
            and not provider.config_owns_stored_key
            and provider.secret_name
        ):
            stored = has_stored_voice_secret(provider.secret_name)
        return reason is None, reason, resolution.source, stored

    def _local_stt_descriptor(
        provider_id: str,
        label: str,
        *,
        available: bool,
        unavailable_reason: str | None,
        external_data: bool,
        data_destination: str,
        supports_language: bool = False,
    ) -> dict[str, Any]:
        return {
            "id": provider_id,
            "label": label,
            "roles": ["transcription"],
            "available": available,
            "unavailable_reason": unavailable_reason,
            "external_data": external_data,
            "data_destination": data_destination,
            "streaming": True,
            "models": [],
            "default_model": None,
            "voices": [],
            "default_voice": None,
            "supports_language": supports_language,
            "supports_keyterms": False,
            "supports_speed": False,
        }

    def _cloud_stt_descriptor(
        provider_id: str,
        label: str,
        data_destination: str,
        provider: CloudProviderConfig | None,
        status: tuple[bool, str | None, str, bool],
    ) -> dict[str, Any]:
        ok, reason, cred_source, stored = status
        return {
            "id": provider_id,
            "label": label,
            "roles": ["transcription"],
            "available": ok,
            "unavailable_reason": reason,
            "external_data": True,
            "data_destination": data_destination,
            "streaming": True,
            "models": list(provider.stt_models) if provider else [],
            "default_model": provider.default_stt_model if provider else None,
            "allows_custom_models": bool(provider and not provider.stt_models_pinned),
            "voices": [],
            "default_voice": None,
            "allows_custom_voices": False,
            "supports_language": True,
            "supports_keyterms": True,
            "supports_speed": False,
            "credential_source": cred_source,
            "has_stored_credential": stored,
            "can_manage_credentials": can_manage_credentials,
        }

    def _cloud_tts_descriptor(
        provider_id: str,
        label: str,
        data_destination: str,
        provider: CloudProviderConfig | None,
        status: tuple[bool, str | None, str, bool],
    ) -> dict[str, Any]:
        ok, reason, cred_source, stored = status
        min_speed, max_speed = tts_speed_bounds(provider_id)
        return {
            "id": provider_id,
            "label": label,
            "roles": ["synthesis"],
            "available": ok,
            "unavailable_reason": reason,
            "external_data": True,
            "data_destination": data_destination,
            "streaming": True,
            "models": list(provider.tts_models) if provider else [],
            "default_model": provider.default_tts_model if provider else None,
            "allows_custom_models": bool(provider and not provider.tts_models_pinned),
            "voices": [v.to_dict() for v in provider.voices] if provider else [],
            "default_voice": provider.default_voice if provider else None,
            "allows_custom_voices": bool(provider and not provider.voices_pinned),
            "supports_language": False,
            "supports_keyterms": False,
            "supports_speed": True,
            "min_speed": min_speed,
            "max_speed": max_speed,
            "credential_source": cred_source,
            "has_stored_credential": stored,
            "can_manage_credentials": can_manage_credentials,
        }

    openai_status = credential_status(cfg.openai)
    openai_ok, openai_reason, openai_cred_source, openai_stored = openai_status
    elevenlabs_status = credential_status(cfg.elevenlabs)

    transcription_providers: list[dict[str, Any]] = [
        _local_stt_descriptor(
            PROVIDER_BROWSER,
            "Browser Web Speech",
            available=cfg.enabled,
            unavailable_reason=None if cfg.enabled else REASON_VOICE_DISABLED,
            external_data=True,
            data_destination="Browser speech service (may send audio off-device)",
            supports_language=True,
        ),
        _local_stt_descriptor(
            PROVIDER_SHERPA,
            "Local Server (Sherpa)",
            available=cfg.enabled and sherpa_ok,
            unavailable_reason=REASON_VOICE_DISABLED if not cfg.enabled else sherpa_reason,
            external_data=False,
            data_destination="Local Omnigent server",
        ),
        _cloud_stt_descriptor(
            PROVIDER_OPENAI,
            "OpenAI Realtime Transcription",
            "OpenAI API",
            cfg.openai,
            openai_status,
        ),
        _cloud_stt_descriptor(
            PROVIDER_ELEVENLABS,
            "ElevenLabs Scribe Realtime",
            "ElevenLabs API",
            cfg.elevenlabs,
            elevenlabs_status,
        ),
    ]

    if remote_ok or selected_engine == ENGINE_REMOTE:
        transcription_providers.append(
            _local_stt_descriptor(
                PROVIDER_REMOTE,
                "Remote Dictation Worker",
                available=cfg.enabled and remote_ok,
                unavailable_reason=REASON_VOICE_DISABLED if not cfg.enabled else remote_reason,
                external_data=False,
                data_destination="Operator dictation worker",
            )
        )

    if selected_engine == ENGINE_FAKE:
        transcription_providers.append(
            _local_stt_descriptor(
                PROVIDER_FAKE,
                "Fake Dictation (Test)",
                available=cfg.enabled,
                unavailable_reason=None if cfg.enabled else REASON_VOICE_DISABLED,
                external_data=False,
                data_destination="Local test harness",
            )
        )

    browser_min_speed, browser_max_speed = tts_speed_bounds(PROVIDER_BROWSER)
    synthesis_providers: list[dict[str, Any]] = [
        {
            "id": PROVIDER_BROWSER,
            "label": "Browser Speech Synthesis",
            "roles": ["synthesis"],
            "available": cfg.enabled,
            "unavailable_reason": None if cfg.enabled else REASON_VOICE_DISABLED,
            "external_data": False,
            "data_destination": "Local browser",
            "streaming": False,
            "models": [],
            "default_model": None,
            "allows_custom_models": False,
            "voices": [],
            "default_voice": None,
            "allows_custom_voices": False,
            "supports_language": True,
            "supports_keyterms": False,
            "supports_speed": True,
            "min_speed": browser_min_speed,
            "max_speed": browser_max_speed,
        },
        _cloud_tts_descriptor(
            PROVIDER_OPENAI,
            "OpenAI Text-to-Speech",
            "OpenAI API",
            cfg.openai,
            openai_status,
        ),
        _cloud_tts_descriptor(
            PROVIDER_ELEVENLABS,
            "ElevenLabs Streaming TTS",
            "ElevenLabs API",
            cfg.elevenlabs,
            elevenlabs_status,
        ),
    ]

    conversation_providers: list[dict[str, Any]] = [
        {
            "id": PROVIDER_CASCADED,
            "label": "Turn-based (STT → Agent → TTS)",
            "roles": ["conversation"],
            "available": cfg.enabled,
            "unavailable_reason": None if cfg.enabled else REASON_VOICE_DISABLED,
            "external_data": False,
            "data_destination": "Uses selected dictation & read-aloud providers",
            "streaming": True,
            "models": [],
            "default_model": None,
            "allows_custom_models": False,
            "voices": [],
            "default_voice": None,
            "allows_custom_voices": False,
            "supports_language": True,
            "supports_keyterms": True,
            "supports_speed": True,
            "transport": "cascaded",
            "turn_modes": ["manual", "silence"],
            "supports_barge_in": False,
            "supports_delegation": False,
        },
        {
            "id": PROVIDER_OPENAI_LIVE,
            "label": "OpenAI Realtime (WebRTC + Sideband)",
            "roles": ["conversation"],
            "available": openai_ok,
            "unavailable_reason": openai_reason,
            "external_data": True,
            "data_destination": "OpenAI Realtime WebRTC + server sideband",
            "streaming": True,
            "models": list(cfg.openai.live_models) if cfg.openai else [],
            "default_model": cfg.openai.default_live_model if cfg.openai else None,
            "allows_custom_models": bool(cfg.openai and not cfg.openai.live_models_pinned),
            "voices": [v.to_dict() for v in cfg.openai.voices] if cfg.openai else [],
            "default_voice": cfg.openai.default_voice if cfg.openai else None,
            "allows_custom_voices": bool(cfg.openai and not cfg.openai.voices_pinned),
            "supports_language": False,
            "supports_keyterms": False,
            "supports_speed": False,
            "transport": "webrtc_sideband",
            "turn_modes": ["full_duplex"],
            "supports_barge_in": True,
            "supports_delegation": True,
            "credential_source": openai_cred_source,
            "has_stored_credential": openai_stored,
            "can_manage_credentials": can_manage_credentials,
        },
    ]

    custom_allowed = cfg.custom_cloud_allowed(single_user)
    if not custom_allowed:
        for role_name, providers in (
            ("transcription", transcription_providers),
            ("synthesis", synthesis_providers),
            ("conversation", conversation_providers),
        ):
            allowed = {
                role.provider
                for profile in cfg.profiles.values()
                if (role := getattr(profile, role_name)) is not None
            }
            for provider in providers:
                is_cloud = (
                    cfg.is_cloud_provider(provider["id"]) or provider["id"] == PROVIDER_OPENAI_LIVE
                )
                if is_cloud:
                    provider["allows_custom_models"] = False
                    provider["allows_custom_voices"] = False
                if is_cloud and provider["available"] and provider["id"] not in allowed:
                    provider.update(available=False, unavailable_reason=REASON_CLOUD_DISABLED)
    return {
        "enabled": cfg.enabled,
        "allow_cloud": cfg.allow_cloud,
        "custom_cloud_allowed": custom_allowed,
        "live_auto_dispatch_allowed": cfg.live_auto_dispatch_allowed(single_user=single_user),
        "default_profile": cfg.default_profile,
        "default_dictation_engine": selected_engine,
        "profiles": [profile.to_dict() for profile in cfg.profiles.values()],
        "transcription_providers": transcription_providers,
        "synthesis_providers": synthesis_providers,
        "conversation_providers": conversation_providers,
    }


def normalize_keyterms(raw: Any) -> tuple[str, ...]:
    """Normalize allowlisted technical vocabulary hints (bounded count and length)."""
    if raw is None:
        return ()
    if isinstance(raw, str):
        candidates = [part.strip() for part in raw.split(",")]
    elif isinstance(raw, (list, tuple)):
        candidates = [str(item).strip() for item in raw if isinstance(item, str)]
    else:
        return ()
    cleaned: list[str] = []
    seen: set[str] = set()
    for term in candidates:
        if not term or len(term) > MAX_KEYTERM_CHARS:
            continue
        # Strip control chars / newlines so hints stay single-line vocabulary tokens.
        normalized = re.sub(r"[\r\n\t]+", " ", term).strip()
        if not normalized or normalized.lower() in seen:
            continue
        seen.add(normalized.lower())
        cleaned.append(normalized)
        if len(cleaned) >= MAX_KEYTERMS:
            break
    return tuple(cleaned)


def normalize_language(raw: Any) -> str | None:
    """Validate an optional BCP-47 / ISO-639 language tag (e.g. ``en``, ``en-GB``)."""
    if not isinstance(raw, str):
        return None
    cleaned = raw.strip()
    if not cleaned or len(cleaned) > MAX_LANGUAGE_CHARS:
        return None
    if not _SAFE_LANGUAGE_RE.match(cleaned):
        return None
    return cleaned


def default_voice_settings(config: VoiceServerConfig | None = None) -> dict[str, Any]:
    """Initial user preferences from the operator-selected profile."""
    profile = config.profiles.get(config.default_profile) if config else None
    stt = profile.transcription if profile else None
    tts = profile.synthesis if profile else None
    profile_id = profile.id if profile else DEFAULT_VOICE_PROFILE
    return {
        "profile": profile_id,
        "stt_profile": profile_id if stt or not profile else "custom",
        "tts_profile": profile_id if tts or not profile else "custom",
        "stt_provider": stt.provider if stt else PROVIDER_AUTO,
        "stt_model": stt.model if stt else None,
        "stt_language": stt.language if stt else None,
        "stt_keyterms": list(stt.keyterms) if stt else [],
        "tts_provider": tts.provider if tts else PROVIDER_BROWSER,
        "tts_model": tts.model if tts else None,
        "tts_voice": tts.voice if tts else None,
        "tts_speed": tts.speed if tts and tts.speed is not None else DEFAULT_TTS_SPEED,
        "conversation_mode": "cascaded",
        "conversation_profile": profile_id if profile and profile.conversation else "custom",
        "conversation_model": None,
        "conversation_voice": None,
        "conversation_instructions": None,
        "conversation_turn_mode": "manual",
        "conversation_live_dispatch": "confirm",
        "cloud_opt_in": False,
    }


def normalize_conversation_instructions(raw: Any) -> str | None:
    """Normalize an optional bounded live-voice style addendum."""
    if not isinstance(raw, str):
        return None
    cleaned = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]+", "", raw).strip()
    if not cleaned:
        return None
    return cleaned[:MAX_CONVERSATION_INSTRUCTIONS_CHARS]


def normalize_voice_settings(raw: Any) -> dict[str, Any]:
    """Validate and normalize a persisted or submitted user voice settings object."""
    defaults = default_voice_settings()
    if not isinstance(raw, Mapping):
        return defaults

    def profile_id(key: str) -> str:
        value = raw.get(key, raw.get("profile"))
        if isinstance(value, str) and _SAFE_ID_RE.fullmatch(value.strip()):
            return value.strip()
        return defaults["profile"]

    stt_profile = profile_id("stt_profile")
    tts_profile = profile_id("tts_profile")

    valid_stt = {
        PROVIDER_AUTO,
        PROVIDER_BROWSER,
        PROVIDER_SHERPA,
        PROVIDER_REMOTE,
        PROVIDER_OPENAI,
        PROVIDER_ELEVENLABS,
        PROVIDER_FAKE,
    }
    stt_provider_raw = raw.get("stt_provider")
    stt_provider = (
        stt_provider_raw.strip().lower()
        if isinstance(stt_provider_raw, str) and stt_provider_raw.strip().lower() in valid_stt
        else defaults["stt_provider"]
    )

    stt_model_raw = raw.get("stt_model")
    stt_model = (
        stt_model_raw.strip()
        if isinstance(stt_model_raw, str) and is_valid_model_id(stt_model_raw)
        else None
    )

    stt_language = normalize_language(raw.get("stt_language"))
    stt_keyterms = list(normalize_keyterms(raw.get("stt_keyterms")))

    valid_tts = {
        PROVIDER_BROWSER,
        PROVIDER_OPENAI,
        PROVIDER_ELEVENLABS,
    }
    tts_provider_raw = raw.get("tts_provider")
    tts_provider = (
        tts_provider_raw.strip().lower()
        if isinstance(tts_provider_raw, str) and tts_provider_raw.strip().lower() in valid_tts
        else defaults["tts_provider"]
    )

    tts_model_raw = raw.get("tts_model")
    tts_model = (
        tts_model_raw.strip()
        if isinstance(tts_model_raw, str) and is_valid_model_id(tts_model_raw)
        else None
    )

    tts_voice_raw = raw.get("tts_voice")
    tts_voice = (
        tts_voice_raw.strip()
        if isinstance(tts_voice_raw, str) and is_valid_voice_id(tts_voice_raw)
        else None
    )

    speed_raw = raw.get("tts_speed", DEFAULT_TTS_SPEED)
    if isinstance(speed_raw, (int, float)) and not isinstance(speed_raw, bool):
        tts_speed = effective_tts_speed(tts_provider, float(speed_raw))
    else:
        tts_speed = DEFAULT_TTS_SPEED

    cloud_opt_in = raw.get("cloud_opt_in") is True

    conv_mode_raw = raw.get("conversation_mode", "cascaded")
    conversation_mode = (
        conv_mode_raw.strip().lower()
        if isinstance(conv_mode_raw, str)
        and conv_mode_raw.strip().lower() in VALID_CONVERSATION_MODES
        else "cascaded"
    )

    profile = raw.get("conversation_profile")
    conversation_profile = (
        profile.strip()
        if isinstance(profile, str) and _SAFE_ID_RE.fullmatch(profile.strip())
        else "custom"
    )

    conv_model_raw = raw.get("conversation_model")
    conversation_model = (
        conv_model_raw.strip()
        if isinstance(conv_model_raw, str) and is_valid_model_id(conv_model_raw)
        else None
    )

    conv_voice_raw = raw.get("conversation_voice")
    conversation_voice = (
        conv_voice_raw.strip()
        if isinstance(conv_voice_raw, str) and is_valid_voice_id(conv_voice_raw)
        else None
    )

    conversation_instructions = normalize_conversation_instructions(
        raw.get("conversation_instructions")
    )

    conv_turn_raw = raw.get("conversation_turn_mode", "manual")
    conversation_turn_mode = (
        conv_turn_raw.strip().lower()
        if isinstance(conv_turn_raw, str)
        and conv_turn_raw.strip().lower() in VALID_CONVERSATION_TURN_MODES
        else "manual"
    )

    conv_live_dispatch_raw = raw.get("conversation_live_dispatch", "confirm")
    conversation_live_dispatch = (
        conv_live_dispatch_raw.strip().lower()
        if isinstance(conv_live_dispatch_raw, str)
        and conv_live_dispatch_raw.strip().lower() in VALID_CONVERSATION_LIVE_DISPATCH_MODES
        else "confirm"
    )

    return {
        "profile": stt_profile if stt_profile == tts_profile else "custom",
        "stt_profile": stt_profile,
        "tts_profile": tts_profile,
        "stt_provider": stt_provider,
        "stt_model": stt_model,
        "stt_language": stt_language,
        "stt_keyterms": stt_keyterms,
        "tts_provider": tts_provider,
        "tts_model": tts_model,
        "tts_voice": tts_voice,
        "tts_speed": tts_speed,
        "conversation_mode": conversation_mode,
        "conversation_profile": conversation_profile,
        "conversation_model": conversation_model,
        "conversation_voice": conversation_voice,
        "conversation_instructions": conversation_instructions,
        "conversation_turn_mode": conversation_turn_mode,
        "conversation_live_dispatch": conversation_live_dispatch,
        "cloud_opt_in": cloud_opt_in,
    }
