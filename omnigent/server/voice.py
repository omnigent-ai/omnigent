"""Provider-neutral voice configuration, capabilities, and speech-safe text helpers.

Implements the configuration, capability discovery, secret resolution, TLS
verification, and speech-safe text sanitization layers described in
``designs/provider-neutral-voice.md``.

Credentials stay strictly server-side (environment variables or ``keychain:``
references resolved via :func:`omnigent.onboarding.provider_config.resolve_secret`)
and are never serialized into capability responses, client settings, or logs.
"""

from __future__ import annotations

import os
import re
import ssl
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlparse

import certifi

from omnigent.errors import OmnigentError
from omnigent.models.model_fallbacks import (
    ELEVENLABS_VOICE_CATALOG,
    ELEVENLABS_VOICE_SYNTHESIS,
    ELEVENLABS_VOICE_TRANSCRIPTION,
    OPENAI_VOICE_CATALOG,
    OPENAI_VOICE_SYNTHESIS,
    OPENAI_VOICE_TRANSCRIPTION,
    OPENAI_VOICE_TRANSCRIPTION_MANUAL_ONLY,
)
from omnigent.process_logging import redact_log_text
from omnigent.server.dictation import (
    ENGINE_FAKE,
    ENGINE_REMOTE,
    ENGINE_SHERPA,
    _selected_engine_name,
    get_engine_availability_by_name,
)

# Built-in provider IDs.
PROVIDER_AUTO = "auto"
PROVIDER_BROWSER = "browser"
PROVIDER_SHERPA = ENGINE_SHERPA
PROVIDER_REMOTE = ENGINE_REMOTE
PROVIDER_OPENAI = "openai"
PROVIDER_ELEVENLABS = "elevenlabs"
PROVIDER_FAKE = ENGINE_FAKE

# Stable machine-readable unavailability reasons (supplementing dictation.py).
REASON_VOICE_DISABLED = "voice_disabled"
REASON_CLOUD_DISABLED = "cloud_disabled"
REASON_PROVIDER_DISABLED = "provider_disabled"
REASON_API_KEY_MISSING = "api_key_missing"
REASON_UNSUPPORTED_PROVIDER = "unsupported_provider"

# Environment variables.
ALLOW_CLOUD_ENV = "OMNIGENT_VOICE_ALLOW_CLOUD"
OPENAI_API_KEY_ENV = "OPENAI_API_KEY"
OPENAI_VOICE_API_KEY_ENV = "OMNIGENT_VOICE_OPENAI_API_KEY"
OPENAI_STT_MODEL_ENV = "OMNIGENT_VOICE_OPENAI_STT_MODEL"
OPENAI_TTS_MODEL_ENV = "OMNIGENT_VOICE_OPENAI_TTS_MODEL"
OPENAI_TTS_VOICE_ENV = "OMNIGENT_VOICE_OPENAI_TTS_VOICE"

ELEVENLABS_API_KEY_ENV = "ELEVENLABS_API_KEY"
ELEVENLABS_VOICE_API_KEY_ENV = "OMNIGENT_VOICE_ELEVENLABS_API_KEY"
ELEVENLABS_STT_MODEL_ENV = "OMNIGENT_VOICE_ELEVENLABS_STT_MODEL"
ELEVENLABS_TTS_MODEL_ENV = "OMNIGENT_VOICE_ELEVENLABS_TTS_MODEL"
ELEVENLABS_TTS_VOICE_ENV = "OMNIGENT_VOICE_ELEVENLABS_TTS_VOICE"

# Stable server-side secret names stored via omnigent.onboarding.secrets
# (OS keychain with 0600 secrets.json fallback). Never serialized to clients.
VOICE_SECRET_NAMES: dict[str, str] = {
    PROVIDER_OPENAI: "voice_openai_api_key",
    PROVIDER_ELEVENLABS: "voice_elevenlabs_api_key",
}

DEFAULT_OPENAI_BASE_URL = "https://api.openai.com"
DEFAULT_ELEVENLABS_BASE_URL = "https://api.elevenlabs.io"

DEFAULT_OPENAI_STT_MODELS = OPENAI_VOICE_TRANSCRIPTION.model_ids
OPENAI_MANUAL_ONLY_STT_MODELS = frozenset(OPENAI_VOICE_TRANSCRIPTION_MANUAL_ONLY.model_ids)
OPENAI_LIVE_TRANSCRIPTION_MODEL = OPENAI_VOICE_TRANSCRIPTION_MANUAL_ONLY.model_ids[0]
DEFAULT_OPENAI_TTS_MODELS = OPENAI_VOICE_SYNTHESIS.model_ids
DEFAULT_OPENAI_VOICES = OPENAI_VOICE_CATALOG.voices

DEFAULT_ELEVENLABS_STT_MODELS = ELEVENLABS_VOICE_TRANSCRIPTION.model_ids
DEFAULT_ELEVENLABS_TTS_MODELS = ELEVENLABS_VOICE_SYNTHESIS.model_ids
DEFAULT_ELEVENLABS_VOICES = ELEVENLABS_VOICE_CATALOG.voices

DEFAULT_VOICE_PROFILE = "local"

MAX_KEYTERMS = 50
MAX_KEYTERM_CHARS = 64
MAX_LANGUAGE_CHARS = 24
MAX_TTS_INPUT_CHARS = 12_000
MAX_TTS_SPEECH_CHARS = 4_096
MIN_TTS_SPEED = 0.5
MAX_TTS_SPEED = 2.0
DEFAULT_TTS_SPEED = 1.0
VALID_TURN_DETECTION_MODES = frozenset({"server_vad", "manual"})

_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9._:/-]{1,128}$")
_SAFE_VOICE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_SAFE_LANGUAGE_RE = re.compile(r"^[A-Za-z]{2,3}(?:-[A-Za-z0-9]{2,8})*$")


# Speech-safe text sanitization patterns.
_FENCE_RE = re.compile(r"^[ \t]*(`{3,}|~{3,})(.*)$")
_QUOTE_PREFIX_RE = re.compile(r"^(?: {0,3}>[ \t]?)+")
_LIST_PREFIX_RE = re.compile(r"^[ \t]*(?:(?:[-+*]|[0-9]{1,9}[.)])[ \t]+)+")
_CLI_SECRET_RE = re.compile(
    r"""(?i)(?<![\w-])--[\w-]*(?:password|passwd|token|secret|api[_-]?key|credential)[ \t]+"""
    r"""(?:(`+)(?!`)[\s\S]*?(?<!`)\1(?!`)|(?:'[^'\n]*'|"(?:\\.|[^"\\\n])*"|\\[^\n]|[^\s'"`\\])+)"""
)
_CODE_SECRET_RE = re.compile(
    r"""(?i)(?<![\w.-])[\w.-]*(?:token|api(?:[_-]|[ \t]+)?key|secret|password|credential)"""
    r"""\b["']?\s*[:=]\s*(`+)(?!`)[\s\S]*?(?<!`)\1(?!`)"""
)
_FORMATTED_LABEL_RE = re.compile(r"(\*\*|__)([\w .-]+)([:=]?)\1")
_SPEECH_AUTHORIZATION_RE = re.compile(
    r"""(?i)\bauthorization\b["']?\s*[:=]\s*(?:"[^"\r\n]*"|'[^'\r\n]*'|[^\r\n]+)"""
)
_INDENTED_CODE_RE = re.compile(r"(?m)^(?:(?: {4}|\t)[^\n]*(?:\n|$))+")
_PRIVATE_KEY_RE = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----",
    re.IGNORECASE,
)
_SECRET_TOKEN_RE = re.compile(
    r"(?:"
    r"\bsk-(?:proj-|ant-|live-|test-)?[A-Za-z0-9_-]{16,}\b"
    r"|\bsk_[A-Za-z0-9_-]{8,}\b"
    r"|\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}\b"
    r"|\bgithub_pat_[A-Za-z0-9_]{20,}\b"
    r"|\bAKIA[0-9A-Z]{16}\b"
    r"|\bxox[baprs]-[A-Za-z0-9-]{12,}\b"
    r"|\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b"
    r"|(?i:\bBearer\s+[A-Za-z0-9._~+/=-]{16,})"
    r")"
)
_MARKDOWN_LINK_RE = re.compile(r"\[([^\]]+)\]\(([a-zA-Z][a-zA-Z0-9+.-]*://[^)\s]+)\)")
_BARE_URL_RE = re.compile(r"\b[a-zA-Z][a-zA-Z0-9+.-]*://[^\s<>\"']+")
_INLINE_CODE_RE = re.compile(r"`([^`\n]+)`")
_HEADING_PREFIX_RE = re.compile(r"(^|\n)[ \t]*#{1,6}[ \t]+")
_BLOCKQUOTE_PREFIX_RE = re.compile(r"(^|\n)[ \t]*>[ \t]?")
_LIST_BULLET_RE = re.compile(r"(^|\n)[ \t]*[-*+][ \t]+")
_TABLE_SEP_RE = re.compile(r"^\s*\|?\s*:?-{3,}:?\s*(\|\s*:?-{3,}:?\s*)*\|?\s*$")
_EMPHASIS_RE = re.compile(r"(\*\*|__|\*|~~)")
_MULTI_SPACE_RE = re.compile(r"[ \t]{2,}")
_MULTI_NEWLINE_RE = re.compile(r"\n{3,}")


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


def build_tls_ssl_context(url: str) -> ssl.SSLContext:
    validate_provider_url(url, allow_ws=True)
    return ssl.create_default_context(cafile=certifi.where())


def _load_stored_voice_secret(secret_name: str) -> str | None:
    from omnigent.onboarding import secrets

    stored = secrets.load_secret(secret_name, include_file_if_missing=True)
    return stored.strip() if stored and stored.strip() else None


def store_voice_credential(provider_id: str, api_key: str) -> None:
    """Persist a provider API key in Omnigent's server-side secret store (write-only)."""
    secret_name = VOICE_SECRET_NAMES.get(provider_id)
    if secret_name is None:
        raise ValueError(f"Unsupported voice credential provider: {provider_id!r}")
    cleaned = api_key.strip()
    if not cleaned or any(ch.isspace() for ch in cleaned):
        raise ValueError("API key must not be empty or contain whitespace")
    from omnigent.onboarding import secrets

    secrets.store_secret(secret_name, cleaned, require_keyring_confirmation=True)


def delete_voice_credential(provider_id: str) -> None:
    """Remove a stored provider API key from Omnigent's server-side secret store."""
    secret_name = VOICE_SECRET_NAMES.get(provider_id)
    if secret_name is None:
        raise ValueError(f"Unsupported voice credential provider: {provider_id!r}")
    from omnigent.onboarding import secrets

    secrets.delete_secret(secret_name, require_keyring_confirmation=True)


def _resolve_secret_with_source(
    *,
    api_key_ref: str | None,
    secret_name: str | None,
    env_vars: tuple[str, ...],
) -> tuple[str | None, str]:
    """Resolve a provider API key and its non-secret source label."""
    if api_key_ref:
        try:
            from omnigent.onboarding.provider_config import resolve_secret

            if secret_name and api_key_ref == f"keychain:{secret_name}":
                return _load_stored_voice_secret(secret_name), "config"
            value = resolve_secret(api_key_ref).strip()
            if value:
                return value, "config"
        except Exception:  # noqa: BLE001 - missing secret reports unavailable, not crash
            return None, "config"
        return None, "config"
    try:
        stored = _load_stored_voice_secret(secret_name) if secret_name else None
    except (OmnigentError, OSError, ValueError):
        return None, "unavailable"
    if stored:
        return stored, "keychain"
    for var in env_vars:
        raw = os.environ.get(var, "").strip()
        if raw:
            return raw, "env"
    return None, "none"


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
    stt_models_pinned: bool = False
    tts_models_pinned: bool = False
    voices_pinned: bool = False
    enable_logging: bool | None = None
    timeout_s: float = 15.0

    def allows_stt_model(self, model: str) -> bool:
        if not is_valid_model_id(model):
            return False
        return not self.stt_models_pinned or model in self.stt_models

    def allows_tts_model(self, model: str) -> bool:
        if not is_valid_model_id(model):
            return False
        return not self.tts_models_pinned or model in self.tts_models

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

    def credential(self) -> tuple[str | None, str]:
        return _resolve_secret_with_source(
            api_key_ref=self.api_key_ref, secret_name=self.secret_name, env_vars=self.env_vars
        )

    def resolve_api_key(self) -> str | None:
        return self.credential()[0]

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

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "label": self.label,
            "transcription": self.transcription.to_dict() if self.transcription else None,
            "synthesis": self.synthesis.to_dict() if self.synthesis else None,
        }


@dataclass(frozen=True)
class VoiceServerConfig:
    """Resolved server-side voice configuration (non-secret settings + secret refs)."""

    enabled: bool = True
    allow_cloud: bool = True
    custom_cloud_granted: bool = False
    default_profile: str = DEFAULT_VOICE_PROFILE
    profiles: dict[str, VoiceProfileSpec] = field(default_factory=dict)
    openai: CloudProviderConfig | None = None
    elevenlabs: CloudProviderConfig | None = None

    def custom_cloud_allowed(self, single_user: bool) -> bool:
        return self.enabled and self.allow_cloud and (single_user or self.custom_cloud_granted)

    def cloud_provider(self, name: str) -> CloudProviderConfig | None:
        return {PROVIDER_OPENAI: self.openai, PROVIDER_ELEVENLABS: self.elevenlabs}.get(name)


def _coerce_str_tuple(raw: Any, fallback: tuple[str, ...]) -> tuple[str, ...]:
    if not isinstance(raw, list):
        return fallback
    items = tuple(
        dict.fromkeys(str(item).strip() for item in raw if isinstance(item, str) and item.strip())
    )
    return items or fallback


def _coerce_voices(raw: Any, fallback: tuple[tuple[str, str], ...]) -> tuple[VoiceOption, ...]:
    if isinstance(raw, list):
        parsed: list[VoiceOption] = []
        seen: set[str] = set()
        for entry in raw:
            if isinstance(entry, str) and entry.strip():
                vid = entry.strip()
                if vid not in seen and _SAFE_VOICE_ID_RE.match(vid):
                    seen.add(vid)
                    parsed.append(VoiceOption(id=vid, label=vid))
            elif isinstance(entry, Mapping):
                vid = str(entry.get("id", "")).strip()
                label = str(entry.get("label", "")).strip() or vid
                if vid and vid not in seen and _SAFE_VOICE_ID_RE.match(vid):
                    seen.add(vid)
                    parsed.append(VoiceOption(id=vid, label=label))
        if parsed:
            return tuple(parsed)
    return tuple(VoiceOption(id=vid, label=label) for vid, label in fallback)


def is_valid_model_id(model: str) -> bool:
    """Validate upstream model identifier syntax without pinning a closed catalog."""
    cleaned = model.strip()
    return bool(cleaned and ".." not in cleaned and _SAFE_ID_RE.match(cleaned))


def is_valid_voice_id(voice: str) -> bool:
    """Validate upstream voice identifier syntax (safe for URL path & JSON payloads)."""
    cleaned = voice.strip()
    return bool(cleaned and _SAFE_VOICE_ID_RE.match(cleaned))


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


def resolve_turn_detection(provider: str, model: str, requested: str | None) -> str:
    if provider == PROVIDER_ELEVENLABS or (
        provider == PROVIDER_OPENAI and model in OPENAI_MANUAL_ONLY_STT_MODELS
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
    raw: Any, *, profile_logging: bool | None, stt_defaults: Mapping[str, str] | None = None
) -> VoiceRoleSpec | None:
    if not isinstance(raw, Mapping):
        return None
    provider = str(raw.get("provider", "")).strip().lower()
    if not provider:
        return None
    model = (
        str(raw["model"]).strip()
        if isinstance(raw.get("model"), str) and raw["model"].strip()
        else None
    )
    voice = (
        str(raw["voice"]).strip()
        if isinstance(raw.get("voice"), str) and raw["voice"].strip()
        else None
    )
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
    if provider == PROVIDER_OPENAI and (profile_logging is False or role_logging is False):
        raise ValueError("OpenAI voice does not support the enable_logging setting.")
    if stt_defaults and provider in stt_defaults:
        turn_detection = resolve_turn_detection(
            provider, model or stt_defaults[provider], turn_detection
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
) -> CloudProviderConfig:
    cfg = raw if isinstance(raw, Mapping) else {}
    enabled = _enabled(cfg.get("enabled", True))
    api_key_ref_raw = cfg.get("api_key_ref")
    api_key_ref = (
        api_key_ref_raw.strip()
        if isinstance(api_key_ref_raw, str) and api_key_ref_raw.strip()
        else None
    )
    stt_models_explicit = _coerce_str_tuple(cfg.get("stt_models"), ())
    stt_models_pinned = bool(stt_models_explicit)
    stt_models = stt_models_explicit or default_stt_models
    default_stt_model = (
        os.environ.get(stt_model_env, "").strip()
        or (
            str(cfg.get("default_stt_model", "")).strip()
            if isinstance(cfg.get("default_stt_model"), str)
            else ""
        )
        or stt_models[0]
    )
    if default_stt_model not in stt_models:
        stt_models = (default_stt_model, *stt_models)

    tts_models_explicit = _coerce_str_tuple(cfg.get("tts_models"), ())
    tts_models_pinned = bool(tts_models_explicit)
    tts_models = tts_models_explicit or default_tts_models
    default_tts_model = (
        os.environ.get(tts_model_env, "").strip()
        or (
            str(cfg.get("default_tts_model", "")).strip()
            if isinstance(cfg.get("default_tts_model"), str)
            else ""
        )
        or tts_models[0]
    )
    if default_tts_model not in tts_models:
        tts_models = (default_tts_model, *tts_models)

    voices_explicit = _coerce_voices(cfg.get("voices"), ())
    voices_pinned = bool(voices_explicit)
    voices = voices_explicit or _coerce_voices(None, default_voices)
    default_voice = (
        os.environ.get(tts_voice_env, "").strip()
        or (
            str(cfg.get("default_voice", "")).strip()
            if isinstance(cfg.get("default_voice"), str)
            else ""
        )
        or voices[0].id
    )
    if default_voice not in {v.id for v in voices} and _SAFE_VOICE_ID_RE.match(default_voice):
        voices = (VoiceOption(id=default_voice, label=default_voice), *voices)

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
        stt_models_pinned=stt_models_pinned,
        tts_models_pinned=tts_models_pinned,
        voices_pinned=voices_pinned,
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
            cfg.provider_id: cfg.default_stt_model for cfg in (openai_cfg, elevenlabs_cfg)
        }
        for profile_id, raw_profile in raw_profiles.items():
            pid = str(profile_id).strip()
            if (
                pid == "custom"
                or not _SAFE_ID_RE.match(pid)
                or not isinstance(raw_profile, Mapping)
            ):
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
            except ValueError:
                continue
            profiles[pid] = VoiceProfileSpec(
                id=pid, label=label, transcription=transcription, synthesis=synthesis
            )

    if DEFAULT_VOICE_PROFILE not in profiles:
        profiles[DEFAULT_VOICE_PROFILE] = VoiceProfileSpec(
            id=DEFAULT_VOICE_PROFILE,
            label="Automatic dictation / local read-aloud",
            transcription=VoiceRoleSpec(provider=PROVIDER_AUTO),
            synthesis=VoiceRoleSpec(provider=PROVIDER_BROWSER),
        )

    default_profile_raw = voice_cfg.get("default_profile")
    default_profile = (
        default_profile_raw.strip()
        if isinstance(default_profile_raw, str) and default_profile_raw.strip() in profiles
        else DEFAULT_VOICE_PROFILE
    )

    return VoiceServerConfig(
        enabled=enabled,
        allow_cloud=allow_cloud,
        custom_cloud_granted=_enabled(voice_cfg.get("allow_cloud")) or _enabled(cloud_env),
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
        key, source = provider.credential()
        reason = provider.disabled_reason(voice_enabled=cfg.enabled, allow_cloud=cfg.allow_cloud)
        if not reason and not key:
            reason = (
                "credential_unavailable" if source == "unavailable" else REASON_API_KEY_MISSING
            )
        stored = source == "keychain"
        if source == "config" and not provider.config_owns_stored_key and provider.secret_name:
            try:
                stored = bool(_load_stored_voice_secret(provider.secret_name))
            except (OmnigentError, OSError, ValueError):
                stored = False
        return reason is None, reason, source, stored

    openai_ok, openai_reason, openai_cred_source, openai_stored = credential_status(cfg.openai)
    elevenlabs_ok, elevenlabs_reason, elevenlabs_cred_source, elevenlabs_stored = (
        credential_status(cfg.elevenlabs)
    )

    transcription_providers: list[dict[str, Any]] = [
        {
            "id": PROVIDER_BROWSER,
            "label": "Browser Web Speech",
            "roles": ["transcription"],
            "available": cfg.enabled,
            "unavailable_reason": None if cfg.enabled else REASON_VOICE_DISABLED,
            "external_data": True,
            "data_destination": "Browser speech service (may send audio off-device)",
            "streaming": True,
            "models": [],
            "default_model": None,
            "voices": [],
            "default_voice": None,
            "supports_language": True,
            "supports_keyterms": False,
            "supports_speed": False,
        },
        {
            "id": PROVIDER_SHERPA,
            "label": "Local Server (Sherpa)",
            "roles": ["transcription"],
            "available": cfg.enabled and sherpa_ok,
            "unavailable_reason": (REASON_VOICE_DISABLED if not cfg.enabled else sherpa_reason),
            "external_data": False,
            "data_destination": "Local Omnigent server",
            "streaming": True,
            "models": [],
            "default_model": None,
            "voices": [],
            "default_voice": None,
            "supports_language": False,
            "supports_keyterms": False,
            "supports_speed": False,
        },
        {
            "id": PROVIDER_OPENAI,
            "label": "OpenAI Realtime Transcription",
            "roles": ["transcription"],
            "available": openai_ok,
            "unavailable_reason": openai_reason,
            "external_data": True,
            "data_destination": "OpenAI API",
            "streaming": True,
            "models": list(cfg.openai.stt_models) if cfg.openai else [],
            "default_model": cfg.openai.default_stt_model if cfg.openai else None,
            "allows_custom_models": bool(cfg.openai and not cfg.openai.stt_models_pinned),
            "voices": [],
            "default_voice": None,
            "allows_custom_voices": False,
            "supports_language": True,
            "supports_keyterms": True,
            "supports_speed": False,
            "credential_source": openai_cred_source,
            "has_stored_credential": openai_stored,
            "can_manage_credentials": can_manage_credentials,
        },
        {
            "id": PROVIDER_ELEVENLABS,
            "label": "ElevenLabs Scribe Realtime",
            "roles": ["transcription"],
            "available": elevenlabs_ok,
            "unavailable_reason": elevenlabs_reason,
            "external_data": True,
            "data_destination": "ElevenLabs API",
            "streaming": True,
            "models": list(cfg.elevenlabs.stt_models) if cfg.elevenlabs else [],
            "default_model": cfg.elevenlabs.default_stt_model if cfg.elevenlabs else None,
            "allows_custom_models": bool(cfg.elevenlabs and not cfg.elevenlabs.stt_models_pinned),
            "voices": [],
            "default_voice": None,
            "allows_custom_voices": False,
            "supports_language": True,
            "supports_keyterms": True,
            "supports_speed": False,
            "credential_source": elevenlabs_cred_source,
            "has_stored_credential": elevenlabs_stored,
            "can_manage_credentials": can_manage_credentials,
        },
    ]

    if remote_ok or selected_engine == ENGINE_REMOTE:
        transcription_providers.append(
            {
                "id": PROVIDER_REMOTE,
                "label": "Remote Dictation Worker",
                "roles": ["transcription"],
                "available": cfg.enabled and remote_ok,
                "unavailable_reason": (
                    REASON_VOICE_DISABLED if not cfg.enabled else remote_reason
                ),
                "external_data": False,
                "data_destination": "Operator dictation worker",
                "streaming": True,
                "models": [],
                "default_model": None,
                "voices": [],
                "default_voice": None,
                "supports_language": False,
                "supports_keyterms": False,
                "supports_speed": False,
            }
        )

    if selected_engine == ENGINE_FAKE:
        transcription_providers.append(
            {
                "id": PROVIDER_FAKE,
                "label": "Fake Dictation (Test)",
                "roles": ["transcription"],
                "available": cfg.enabled,
                "unavailable_reason": None if cfg.enabled else REASON_VOICE_DISABLED,
                "external_data": False,
                "data_destination": "Local test harness",
                "streaming": True,
                "models": [],
                "default_model": None,
                "voices": [],
                "default_voice": None,
                "supports_language": False,
                "supports_keyterms": False,
                "supports_speed": False,
            }
        )

    browser_min_speed, browser_max_speed = tts_speed_bounds(PROVIDER_BROWSER)
    openai_min_speed, openai_max_speed = tts_speed_bounds(PROVIDER_OPENAI)
    elevenlabs_min_speed, elevenlabs_max_speed = tts_speed_bounds(PROVIDER_ELEVENLABS)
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
        {
            "id": PROVIDER_OPENAI,
            "label": "OpenAI Text-to-Speech",
            "roles": ["synthesis"],
            "available": openai_ok,
            "unavailable_reason": openai_reason,
            "external_data": True,
            "data_destination": "OpenAI API",
            "streaming": True,
            "models": list(cfg.openai.tts_models) if cfg.openai else [],
            "default_model": cfg.openai.default_tts_model if cfg.openai else None,
            "allows_custom_models": bool(cfg.openai and not cfg.openai.tts_models_pinned),
            "voices": [v.to_dict() for v in cfg.openai.voices] if cfg.openai else [],
            "default_voice": cfg.openai.default_voice if cfg.openai else None,
            "allows_custom_voices": bool(cfg.openai and not cfg.openai.voices_pinned),
            "supports_language": False,
            "supports_keyterms": False,
            "supports_speed": True,
            "min_speed": openai_min_speed,
            "max_speed": openai_max_speed,
            "credential_source": openai_cred_source,
            "has_stored_credential": openai_stored,
            "can_manage_credentials": can_manage_credentials,
        },
        {
            "id": PROVIDER_ELEVENLABS,
            "label": "ElevenLabs Streaming TTS",
            "roles": ["synthesis"],
            "available": elevenlabs_ok,
            "unavailable_reason": elevenlabs_reason,
            "external_data": True,
            "data_destination": "ElevenLabs API",
            "streaming": True,
            "models": list(cfg.elevenlabs.tts_models) if cfg.elevenlabs else [],
            "default_model": cfg.elevenlabs.default_tts_model if cfg.elevenlabs else None,
            "allows_custom_models": bool(cfg.elevenlabs and not cfg.elevenlabs.tts_models_pinned),
            "voices": [v.to_dict() for v in cfg.elevenlabs.voices] if cfg.elevenlabs else [],
            "default_voice": cfg.elevenlabs.default_voice if cfg.elevenlabs else None,
            "allows_custom_voices": bool(cfg.elevenlabs and not cfg.elevenlabs.voices_pinned),
            "supports_language": False,
            "supports_keyterms": False,
            "supports_speed": True,
            "min_speed": elevenlabs_min_speed,
            "max_speed": elevenlabs_max_speed,
            "credential_source": elevenlabs_cred_source,
            "has_stored_credential": elevenlabs_stored,
            "can_manage_credentials": can_manage_credentials,
        },
    ]

    custom_allowed = cfg.custom_cloud_allowed(single_user)
    if not custom_allowed:
        for role_name, providers in (
            ("transcription", transcription_providers),
            ("synthesis", synthesis_providers),
        ):
            allowed = {
                role.provider
                for profile in cfg.profiles.values()
                if (role := getattr(profile, role_name)) is not None
            }
            for provider in providers:
                if cfg.cloud_provider(provider["id"]):
                    provider["allows_custom_models"] = False
                    provider["allows_custom_voices"] = False
                if (
                    cfg.cloud_provider(provider["id"])
                    and provider["available"]
                    and provider["id"] not in allowed
                ):
                    provider.update(available=False, unavailable_reason=REASON_CLOUD_DISABLED)

    return {
        "enabled": cfg.enabled,
        "allow_cloud": cfg.allow_cloud,
        "custom_cloud_allowed": custom_allowed,
        "default_profile": cfg.default_profile,
        "default_dictation_engine": selected_engine,
        "profiles": [profile.to_dict() for profile in cfg.profiles.values()],
        "transcription_providers": transcription_providers,
        "synthesis_providers": synthesis_providers,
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
        "cloud_opt_in": False,
    }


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
        if isinstance(stt_model_raw, str)
        and stt_model_raw.strip()
        and _SAFE_ID_RE.match(stt_model_raw.strip())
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
        if isinstance(tts_model_raw, str)
        and tts_model_raw.strip()
        and _SAFE_ID_RE.match(tts_model_raw.strip())
        else None
    )

    tts_voice_raw = raw.get("tts_voice")
    tts_voice = (
        tts_voice_raw.strip()
        if isinstance(tts_voice_raw, str)
        and tts_voice_raw.strip()
        and _SAFE_VOICE_ID_RE.match(tts_voice_raw.strip())
        else None
    )

    speed_raw = raw.get("tts_speed", DEFAULT_TTS_SPEED)
    if isinstance(speed_raw, (int, float)) and not isinstance(speed_raw, bool):
        tts_speed = effective_tts_speed(tts_provider, float(speed_raw))
    else:
        tts_speed = DEFAULT_TTS_SPEED

    cloud_opt_in = raw.get("cloud_opt_in") is True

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
        "cloud_opt_in": cloud_opt_in,
    }


def _omit_markdown_blocks(text: str) -> str:
    lines = text.splitlines()
    out: list[str] = []
    idx = 0
    fence = ""
    fence_depth = 0
    list_indent = 0
    while idx < len(lines):
        line = lines[idx]
        prefix = _QUOTE_PREFIX_RE.match(line)
        depth = prefix[0].count(">") if prefix else 0
        content = (line[prefix.end() :] if prefix else line).expandtabs(4)
        if depth < fence_depth or (
            fence
            and depth == fence_depth
            and list_indent
            and content.strip()
            and len(content) - len(content.lstrip(" ")) < list_indent
        ):
            fence = ""
        list_prefix = _LIST_PREFIX_RE.match(content) if not fence else None
        marker = _FENCE_RE.match(content[list_prefix.end() :] if list_prefix else content)
        if fence:
            if (
                depth == fence_depth
                and marker
                and marker[1].startswith(fence)
                and not marker[2].strip()
            ):
                fence = ""
            idx += 1
            continue
        if marker:
            fence = marker[1]
            fence_depth = depth
            list_indent = list_prefix.end() if list_prefix else 0
            out.append("Code block omitted.")
            idx += 1
            continue
        if idx + 1 < len(lines) and "|" in lines[idx] and _TABLE_SEP_RE.match(lines[idx + 1]):
            idx += 2
            while idx < len(lines) and "|" in lines[idx] and lines[idx].strip():
                idx += 1
            out.append("Table omitted.")
            continue
        out.append(lines[idx])
        idx += 1
    return "\n".join(out)


TRUNCATION_NOTICE = "... reply truncated for read-aloud"


def sanitize_text_for_speech(text: str) -> str:
    """Return speech-safe prose before applying the provider length limit."""
    cleaned = _PRIVATE_KEY_RE.sub("Redacted private key.", text)
    cleaned = _omit_markdown_blocks(cleaned)
    cleaned = _FORMATTED_LABEL_RE.sub(r"\2\3", cleaned)
    cleaned = _CODE_SECRET_RE.sub("redacted secret", cleaned)
    cleaned = _CLI_SECRET_RE.sub("redacted secret", cleaned)
    cleaned = _SPEECH_AUTHORIZATION_RE.sub("redacted secret", cleaned)
    cleaned = _MARKDOWN_LINK_RE.sub(r"\1", cleaned)
    cleaned = _BARE_URL_RE.sub("link", cleaned)
    cleaned = _SECRET_TOKEN_RE.sub("redacted secret", cleaned)
    cleaned = redact_log_text(cleaned).replace("[REDACTED]", "redacted secret")
    cleaned = _INDENTED_CODE_RE.sub("Code block omitted.\n", cleaned)
    cleaned = _INLINE_CODE_RE.sub(
        lambda m: (
            m.group(1) if len(m.group(1)) <= 48 and "/" not in m.group(1) else "code snippet"
        ),
        cleaned,
    )
    cleaned = _HEADING_PREFIX_RE.sub(r"\1", cleaned)
    cleaned = _BLOCKQUOTE_PREFIX_RE.sub(r"\1", cleaned)
    cleaned = _LIST_BULLET_RE.sub(r"\1", cleaned)
    cleaned = _EMPHASIS_RE.sub("", cleaned)

    cleaned = _MULTI_SPACE_RE.sub(" ", cleaned)
    cleaned = _MULTI_NEWLINE_RE.sub("\n\n", cleaned)
    return cleaned.strip()
