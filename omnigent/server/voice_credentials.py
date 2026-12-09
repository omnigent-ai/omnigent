"""Server-side voice provider credential storage and resolution.

Credentials stay strictly server-side (environment variables or ``keychain:``
references resolved via :mod:`omnigent.onboarding.secrets` /
:func:`omnigent.onboarding.provider_config.resolve_secret`) and are never
serialized into capability responses, client settings, or logs.
"""

from __future__ import annotations

import os
from dataclasses import dataclass

from omnigent.errors import OmnigentError

# Stable server-side secret names stored via omnigent.onboarding.secrets
# (OS keychain with 0600 secrets.json fallback). Never serialized to clients.
VOICE_SECRET_NAMES: dict[str, str] = {
    "openai": "voice_openai_api_key",
    "elevenlabs": "voice_elevenlabs_api_key",
}

REASON_CREDENTIAL_UNAVAILABLE = "credential_unavailable"


@dataclass(frozen=True)
class CredentialResolution:
    """Resolved credential value and non-secret diagnostic provenance."""

    value: str | None
    source: str
    unavailable: bool = False


def _load_stored_voice_secret(secret_name: str) -> str | None:
    from omnigent.onboarding import secrets

    stored = secrets.load_secret(secret_name, include_file_if_missing=True)
    return stored.strip() if stored and stored.strip() else None


def has_stored_voice_secret(secret_name: str | None) -> bool:
    """Return whether a stored voice secret exists in the local secret store."""
    if not secret_name:
        return False
    try:
        return bool(_load_stored_voice_secret(secret_name))
    except (OmnigentError, OSError, ValueError):
        return False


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


def resolve_secret_with_status(
    *,
    api_key_ref: str | None,
    secret_name: str | None,
    env_vars: tuple[str, ...],
) -> CredentialResolution:
    """Resolve a provider API key, its non-secret source label, and store availability."""
    if api_key_ref:
        if api_key_ref.startswith("keychain:"):
            ref_name = api_key_ref[len("keychain:") :]
            try:
                if secret_name and ref_name == secret_name:
                    value = _load_stored_voice_secret(secret_name)
                else:
                    from omnigent.onboarding import secrets

                    raw = secrets.load_secret(ref_name)
                    value = raw.strip() if raw and raw.strip() else None
            except (OmnigentError, OSError, ValueError):
                return CredentialResolution(value=None, source="config", unavailable=True)
            return CredentialResolution(value=value, source="config", unavailable=False)
        try:
            from omnigent.onboarding.provider_config import resolve_secret

            value = resolve_secret(api_key_ref).strip()
            if value:
                return CredentialResolution(value=value, source="config", unavailable=False)
        except Exception:  # noqa: BLE001 - missing secret reports unavailable, not crash
            return CredentialResolution(value=None, source="config", unavailable=False)
        return CredentialResolution(value=None, source="config", unavailable=False)

    keyring_unavailable = False
    stored: str | None = None
    if secret_name:
        try:
            stored = _load_stored_voice_secret(secret_name)
        except (OmnigentError, OSError, ValueError):
            keyring_unavailable = True
    if stored:
        return CredentialResolution(value=stored, source="keychain", unavailable=False)
    for var in env_vars:
        raw = os.environ.get(var, "").strip()
        if raw:
            return CredentialResolution(value=raw, source="env", unavailable=False)
    if keyring_unavailable:
        return CredentialResolution(value=None, source="unavailable", unavailable=True)
    return CredentialResolution(value=None, source="none", unavailable=False)


def _resolve_secret_with_source(
    *,
    api_key_ref: str | None,
    secret_name: str | None,
    env_vars: tuple[str, ...],
) -> tuple[str | None, str]:
    """Resolve a provider API key and its non-secret source label."""
    res = resolve_secret_with_status(
        api_key_ref=api_key_ref,
        secret_name=secret_name,
        env_vars=env_vars,
    )
    return res.value, res.source
