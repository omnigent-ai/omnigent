"""AWS KMS-backed encryption for integration secrets stored at rest.

Integration credentials (GitHub App tokens today; MCP connector secrets later)
are encrypted before they touch the database. Encryption is envelope-style:
a per-secret AES-256-GCM data key encrypts locally and only that key is wrapped
by AWS KMS, whose key material never leaves KMS; the server holds only an IAM
permission to call ``Encrypt``/``Decrypt`` (granted via IRSA — no key or master
secret lives in the process or its environment). Each secret is bound to its
row's identity — ``(workspace_id, user_id, provider, account_id)`` — passed as
the KMS *encryption context*, so a ciphertext can only be decrypted by
presenting the same identity. That is per-user encryption enforced by KMS, not
by a key the server derives, and there is no global-key path.

A deployment selects the key with ``OMNIGENT_CREDENTIAL_KMS_KEY_ID``; unset ⇒
the credential store, and every integration built on it, is disabled. There is
no non-KMS fallback. See ``designs/CREDENTIAL_STORE.md``.
"""

from __future__ import annotations

import base64
import json
import logging
import os
from collections.abc import Callable, Mapping
from typing import Any, NamedTuple, Protocol, runtime_checkable

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

_logger = logging.getLogger(__name__)

#: A row's identity, passed as the encryption ``context`` so each
#: ``(workspace, user, provider, account)`` is bound to its own ciphertext.
SecretContext = Mapping[str, str]

#: Names the AWS KMS key (id, ARN, or ``alias/…``) used to encrypt integration
#: secrets. Owned by the credential store, not any one provider, so every
#: "Connect …" integration shares it. Unset ⇒ the store is disabled.
CREDENTIAL_KMS_KEY_ENV_VAR = "OMNIGENT_CREDENTIAL_KMS_KEY_ID"

#: Optional explicit backend selector for the credential store's cipher
#: (``kms`` | ``vault``). Set it to pick a backend per server; its key env var is
#: then required. Unset ⇒ the single configured backend is auto-detected, and
#: configuring more than one without this selector is an error.
CREDENTIAL_CIPHER_ENV_VAR = "OMNIGENT_CREDENTIAL_CIPHER"

#: KMS error codes that mean "this ciphertext can't be read under this identity"
#: — a wrong/rotated key, a mismatched encryption context, or a corrupt blob.
#: These degrade to "reconnect" (``decrypt`` → ``None``); anything else
#: (AccessDenied, disabled key, throttling) is operational and propagates.
_SOFT_FAIL_KMS_CODES = frozenset({"InvalidCiphertextException", "IncorrectKeyException"})

#: Envelope format for every new encryption, both backends: a per-secret random
#: AES-256-GCM data key encrypts the plaintext locally and only the 32-byte data
#: key is wrapped by the backend (KMS ``Encrypt`` / Vault Transit), bound to the
#: row identity exactly as direct encryption was. This lifts the 4096-byte KMS
#: ``Encrypt`` plaintext cap (OAuth token blobs exceed it) and keeps plaintext
#: out of the backend call. Stored as ``osenv1:<base64url(JSON header)>`` with
#: ``{v, alg, backend, key_name?, wrapped_key, nonce, ciphertext}`` (binary
#: fields base64). The prefix cannot occur in a legacy ciphertext (KMS legacy is
#: plain base64, whose alphabet has no ``:``; Vault legacy starts ``osvault:``),
#: so legacy rows are detected unambiguously and still decrypt.
_ENVELOPE_PREFIX = "osenv1:"
_ENVELOPE_VERSION = 1
_ENVELOPE_ALGORITHM = "AES-256-GCM"
_ENVELOPE_BACKENDS = frozenset({"kms", "vault"})
_DATA_KEY_BYTES = 32
_NONCE_BYTES = 12
_GCM_TAG_BYTES = 16


class _ParsedEnvelope(NamedTuple):
    backend: str
    key_name: str | None
    wrapped_key: str
    nonce: bytes
    ciphertext: bytes


def _canonical_context_bytes(context: SecretContext) -> bytes:
    """Row identity as canonical JSON bytes, empty values dropped.

    Dropping empties matches both backends' context binding (KMS rejects empty
    encryption-context values; Vault drops them for parity), and sorted-key
    JSON is unambiguous — a value containing ``=`` or a newline cannot collide
    two distinct identities onto the same bytes.
    """
    items = {key: value for key, value in context.items() if value != ""}
    return json.dumps(items, sort_keys=True, separators=(",", ":")).encode("utf-8")


def _envelope_aad(backend: str, context: SecretContext) -> bytes:
    """AES-GCM additional data binding the envelope to its row identity.

    Even if a wrapped key somehow unwrapped under another row, the GCM tag
    check fails there, so blobs cannot be swapped between rows.
    """
    return (
        b"omnigent-credential-envelope-v1\x00"
        + backend.encode("ascii")
        + b"\x00"
        + _canonical_context_bytes(context)
    )


def _is_envelope(stored: str) -> bool:
    return stored.startswith(_ENVELOPE_PREFIX)


def _seal_envelope(
    plaintext: bytes,
    *,
    context: SecretContext,
    backend: str,
    key_name: str | None,
    wrap_data_key: Callable[[bytes], str],
) -> str:
    """Encrypt *plaintext* under a fresh data key wrapped by the backend.

    ``wrap_data_key`` receives the 32-byte data key and returns its wrapped
    form as a string (base64 KMS blob / Vault Transit ciphertext), applying
    the backend's own row-identity context binding.
    """
    data_key = os.urandom(_DATA_KEY_BYTES)
    wrapped_key = wrap_data_key(data_key)
    nonce = os.urandom(_NONCE_BYTES)
    ciphertext = AESGCM(data_key).encrypt(nonce, plaintext, _envelope_aad(backend, context))
    header: dict[str, Any] = {
        "v": _ENVELOPE_VERSION,
        "alg": _ENVELOPE_ALGORITHM,
        "backend": backend,
        "wrapped_key": wrapped_key,
        "nonce": base64.b64encode(nonce).decode("ascii"),
        "ciphertext": base64.b64encode(ciphertext).decode("ascii"),
    }
    if key_name is not None:
        header["key_name"] = key_name
    encoded = base64.urlsafe_b64encode(
        json.dumps(header, separators=(",", ":")).encode("utf-8")
    ).decode("ascii")
    return _ENVELOPE_PREFIX + encoded


def _parse_envelope(stored: str) -> _ParsedEnvelope | None:
    """Parse and strictly validate an envelope header, or ``None`` if corrupt."""
    try:
        raw = base64.b64decode(
            stored[len(_ENVELOPE_PREFIX) :].encode("ascii"), altchars=b"-_", validate=True
        )
        header = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return None
    if not isinstance(header, dict):
        return None
    if set(header) - {"v", "alg", "backend", "key_name", "wrapped_key", "nonce", "ciphertext"}:
        return None
    if type(header.get("v")) is not int or header["v"] != _ENVELOPE_VERSION:
        return None
    if header.get("alg") != _ENVELOPE_ALGORITHM or header.get("backend") not in _ENVELOPE_BACKENDS:
        return None
    wrapped_key = header.get("wrapped_key")
    key_name = header.get("key_name")
    if not isinstance(wrapped_key, str) or not wrapped_key:
        return None
    if key_name is not None and not isinstance(key_name, str):
        return None
    nonce_field, ciphertext_field = header.get("nonce"), header.get("ciphertext")
    if not isinstance(nonce_field, str) or not isinstance(ciphertext_field, str):
        return None
    try:
        nonce = base64.b64decode(nonce_field.encode("ascii"), validate=True)
        ciphertext = base64.b64decode(ciphertext_field.encode("ascii"), validate=True)
    except ValueError:
        return None
    if len(nonce) != _NONCE_BYTES or len(ciphertext) < _GCM_TAG_BYTES:
        return None
    return _ParsedEnvelope(
        backend=header["backend"],
        key_name=key_name,
        wrapped_key=wrapped_key,
        nonce=nonce,
        ciphertext=ciphertext,
    )


def _open_envelope(
    parsed: _ParsedEnvelope, data_key: bytes, *, context: SecretContext
) -> bytes | None:
    """Decrypt an envelope with its unwrapped data key; ``None`` on any tamper."""
    if len(data_key) != _DATA_KEY_BYTES:
        return None
    try:
        return AESGCM(data_key).decrypt(
            parsed.nonce, parsed.ciphertext, _envelope_aad(parsed.backend, context)
        )
    except InvalidTag:
        return None


class SecretTooLargeError(ValueError):
    """The serialized secret exceeds the configured encryption backend limit."""


@runtime_checkable
class SecretCipher(Protocol):
    """Port for encrypting integration secrets at rest.

    The credential store depends on this, not on a concrete backend, so the KMS
    implementation can be swapped (e.g. for GCP/Azure KMS or Vault Transit)
    without a schema change. See ``designs/CREDENTIAL_STORE.md``.

    ``context`` is the row's identity (``workspace``/``user``/``provider``/
    ``account``) and is **required** — every secret is bound to a user, there is
    no unbound/global-key path. Decryption must be given the *same* context; a
    mismatch yields ``None`` (⇒ reconnect), never a wrong plaintext.
    """

    def encrypt(self, plaintext: str, *, context: SecretContext) -> str:
        """Return the ciphertext for *plaintext*, bound to *context*."""
        ...

    def decrypt(self, ciphertext: str, *, context: SecretContext) -> str | None:
        """Return the plaintext, or ``None`` when the ciphertext/context is unusable."""
        ...


def build_kms_secret_cipher() -> KmsSecretCipher | None:
    """Build the AWS KMS cipher from ``OMNIGENT_CREDENTIAL_KMS_KEY_ID``, or ``None``.

    ``None`` when the key is unset — the KMS backend is simply not configured.
    boto3 stays lazy: this only reads env and constructs (no SDK import and no AWS
    call until the first encrypt/decrypt).
    """
    key_id = os.environ.get(CREDENTIAL_KMS_KEY_ENV_VAR, "").strip()
    return KmsSecretCipher(key_id) if key_id else None


def build_secret_cipher() -> SecretCipher | None:
    """Construct the credential store's cipher from deployment config, or ``None``.

    The backend is configurable per server. Set ``OMNIGENT_CREDENTIAL_CIPHER`` to
    choose one explicitly (``kms`` or ``vault``); its key env var
    (``OMNIGENT_CREDENTIAL_KMS_KEY_ID`` / ``OMNIGENT_CREDENTIAL_VAULT_KEY``) is then
    required, and a mismatch raises rather than silently disabling the store. When
    the selector is unset, the single configured backend is auto-detected as a
    zero-config convenience; configuring more than one without a selector is an
    error (no silent precedence), and configuring none disables the store
    (``None`` — the caller decides how to surface that). Adding a backend is a new
    registry entry, not a new branch. See ``designs/CREDENTIAL_STORE.md``.
    """
    # hvac / boto3 stay optional: each builder only reads env and constructs, so
    # importing and calling them here pulls no SDK and makes no network call.
    from omnigent.stores.credential_store.vault_cipher import build_vault_secret_cipher

    builders: dict[str, Callable[[], SecretCipher | None]] = {
        "kms": build_kms_secret_cipher,
        "vault": build_vault_secret_cipher,
    }

    selected = os.environ.get(CREDENTIAL_CIPHER_ENV_VAR, "").strip().lower()
    if selected:
        builder = builders.get(selected)
        if builder is None:
            raise ValueError(
                f"{CREDENTIAL_CIPHER_ENV_VAR}={selected!r} is not a known credential "
                f"backend; expected one of {sorted(builders)}."
            )
        cipher = builder()
        if cipher is None:
            raise ValueError(
                f"{CREDENTIAL_CIPHER_ENV_VAR}={selected!r} but its key is unset — "
                "set the backend's key env var."
            )
        return cipher

    # No explicit selector: use the single configured backend, or None if none.
    configured = {name: c for name, build in builders.items() if (c := build()) is not None}
    if len(configured) > 1:
        raise ValueError(
            f"multiple credential backends are configured ({sorted(configured)}); "
            f"set {CREDENTIAL_CIPHER_ENV_VAR} to choose one."
        )
    return next(iter(configured.values()), None)


def _kms_context(context: SecretContext) -> dict[str, str]:
    """Encryption context for a KMS call.

    KMS rejects empty-string encryption-context values, so drop them — done
    consistently on encrypt and decrypt, the binding is unchanged, and the
    remaining fields (workspace/user/provider, plus ``account_id`` only when a
    named account is used) still uniquely identify the row.
    """
    return {k: v for k, v in context.items() if v != ""}


class KmsSecretCipher:
    """:class:`SecretCipher` backed by AWS KMS envelope encryption.

    Each secret gets a fresh AES-256-GCM data key; only that 32-byte key goes
    through ``kms:Encrypt`` under ``key_id`` with the row identity as the
    encryption context, so secrets are no longer capped by the 4096-byte KMS
    ``Encrypt`` plaintext limit. Legacy direct-Encrypt ciphertexts (plain
    base64, no envelope prefix) still decrypt. The KMS client is created
    lazily so importing this module never requires boto3 or AWS credentials —
    only constructing the cipher (which only happens when a key is configured)
    does.

    :param key_id: KMS key id, ARN, or ``alias/…``.
    :param client: Optional pre-built boto3 KMS client (tests inject a fake).
    """

    def __init__(self, key_id: str, *, client: Any | None = None) -> None:
        self._key_id = key_id
        self._client = client

    @property
    def _kms(self) -> Any:
        if self._client is None:
            try:
                import boto3
            except ImportError as exc:  # pragma: no cover - import guard
                raise ImportError(
                    "The AWS KMS credential backend needs boto3. Install it with "
                    "`pip install 'omnigent[kms]'`."
                ) from exc

            self._client = boto3.client("kms")
        return self._client

    def encrypt(self, plaintext: str, *, context: SecretContext) -> str:
        def wrap_data_key(data_key: bytes) -> str:
            response = self._kms.encrypt(
                KeyId=self._key_id,
                Plaintext=data_key,
                EncryptionContext=_kms_context(context),
            )
            return base64.b64encode(response["CiphertextBlob"]).decode("ascii")

        return _seal_envelope(
            plaintext.encode("utf-8"),
            context=context,
            backend="kms",
            key_name=None,
            wrap_data_key=wrap_data_key,
        )

    def _kms_decrypt(self, blob: bytes, *, context: SecretContext) -> bytes | None:
        """One ``kms:Decrypt``; ``None`` on a soft-fail (wrong key/context/corrupt)."""
        from botocore.exceptions import ClientError

        try:
            response = self._kms.decrypt(
                CiphertextBlob=blob,
                EncryptionContext=_kms_context(context),
                KeyId=self._key_id,
            )
        except ClientError as exc:
            code = exc.response.get("Error", {}).get("Code", "")
            if code in _SOFT_FAIL_KMS_CODES:
                _logger.warning(
                    "secretbox: KMS could not decrypt (code=%s: wrong key/context or "
                    "corrupt) — the affected integration will read as disconnected "
                    "until reconnected",
                    code,
                )
                return None
            raise
        return response["Plaintext"]

    def decrypt(self, ciphertext: str, *, context: SecretContext) -> str | None:
        """Return the plaintext for *ciphertext*, or ``None`` if unreadable.

        Returns ``None`` (rather than raising) when the ciphertext was written
        under a different key/context or is corrupt, so a rotated key degrades
        to "reconnect" instead of a 500. Operational failures (access denied,
        disabled key, throttling) propagate — telling the user to reconnect
        wouldn't help and would hide a misconfiguration.
        """
        if _is_envelope(ciphertext):
            return self._decrypt_envelope(ciphertext, context=context)
        # Legacy format: the KMS ciphertext blob itself, base64.
        try:
            blob = base64.b64decode(ciphertext.encode("ascii"), validate=True)
        except ValueError:
            _logger.warning(
                "secretbox: stored ciphertext is not valid base64 (corrupt) — "
                "the affected integration will read as disconnected until reconnected"
            )
            return None
        plaintext = self._kms_decrypt(blob, context=context)
        return plaintext.decode("utf-8") if plaintext is not None else None

    def _decrypt_envelope(self, ciphertext: str, *, context: SecretContext) -> str | None:
        parsed = _parse_envelope(ciphertext)
        if parsed is None or parsed.backend != "kms":
            _logger.warning(
                "secretbox: stored envelope is corrupt or for another backend — "
                "the affected integration will read as disconnected until reconnected"
            )
            return None
        try:
            wrapped_blob = base64.b64decode(parsed.wrapped_key.encode("ascii"), validate=True)
        except ValueError:
            return None
        data_key = self._kms_decrypt(wrapped_blob, context=context)
        if data_key is None:
            return None
        plaintext = _open_envelope(parsed, data_key, context=context)
        if plaintext is None:
            _logger.warning(
                "secretbox: envelope authentication failed (tampered or wrong row) — "
                "the affected integration will read as disconnected until reconnected"
            )
            return None
        return plaintext.decode("utf-8")
