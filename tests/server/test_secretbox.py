"""Tests for the AWS KMS-backed at-rest secret cipher.

These use an in-memory fake KMS client (no AWS, no moto) to exercise
:class:`KmsSecretCipher`'s wrapping, encryption-context binding, and soft-fail
behaviour. Real KMS semantics are covered by the demo end-to-end verification.
"""

from __future__ import annotations

import base64
import json
from typing import Any

import pytest
from botocore.exceptions import ClientError

from omnigent.stores.credential_store.secret_cipher import (
    CREDENTIAL_KMS_KEY_ENV_VAR,
    KmsSecretCipher,
    build_secret_cipher,
)

CTX_ALICE = {"workspace_id": "0", "user_id": "alice", "provider": "github", "account_id": ""}
CTX_BOB = {"workspace_id": "0", "user_id": "bob", "provider": "github", "account_id": ""}


class _FakeKmsClient:
    """In-memory stand-in for boto3's KMS client.

    ``encrypt`` records ``(key_id, encryption_context, plaintext)`` under an
    opaque blob; ``decrypt`` returns the plaintext only when the *same*
    encryption context is presented, otherwise raises the ``ClientError`` KMS
    raises for a context/key mismatch. Like real KMS, ``encrypt`` rejects
    plaintext over the 4096-byte limit.
    """

    def __init__(self) -> None:
        self.store: dict[bytes, tuple[str, dict[str, str], bytes]] = {}
        self.plaintext_lengths: list[int] = []
        self._n = 0

    def encrypt(self, *, KeyId: str, Plaintext: bytes, EncryptionContext: dict[str, str]) -> Any:
        if len(Plaintext) > 4096:
            raise ClientError(
                {"Error": {"Code": "ValidationException", "Message": "plaintext too large"}},
                "Encrypt",
            )
        self.plaintext_lengths.append(len(Plaintext))
        self._n += 1
        blob = f"ct-{self._n}".encode()
        self.store[blob] = (KeyId, dict(EncryptionContext), Plaintext)
        return {"CiphertextBlob": blob, "KeyId": KeyId}

    def decrypt(
        self, *, CiphertextBlob: bytes, EncryptionContext: dict[str, str], KeyId: str | None = None
    ) -> Any:
        entry = self.store.get(CiphertextBlob)
        if entry is None or entry[1] != dict(EncryptionContext):
            raise ClientError(
                {"Error": {"Code": "InvalidCiphertextException", "Message": "mismatch"}},
                "Decrypt",
            )
        return {"Plaintext": entry[2], "KeyId": entry[0]}


def _cipher() -> KmsSecretCipher:
    return KmsSecretCipher("alias/omnigent-credentials", client=_FakeKmsClient())


def test_encrypt_decrypt_roundtrip() -> None:
    box = _cipher()
    ct = box.encrypt("ghu_secret_token", context=CTX_ALICE)
    assert ct != "ghu_secret_token"
    assert box.decrypt(ct, context=CTX_ALICE) == "ghu_secret_token"


def test_wrong_context_returns_none() -> None:
    """A secret encrypted for one identity can't be read under another's."""
    box = _cipher()
    ct = box.encrypt("ghu_alice", context=CTX_ALICE)
    assert box.decrypt(ct, context=CTX_BOB) is None


def test_context_is_required() -> None:
    # There is no unbound/global-key path: the identity is mandatory.
    box = _cipher()
    with pytest.raises(TypeError):
        box.encrypt("x")  # type: ignore[call-arg]


def test_empty_context_values_dropped() -> None:
    # KMS rejects empty encryption-context values; account_id="" is dropped
    # consistently, and a named account still produces a distinct context.
    client = _FakeKmsClient()
    box = KmsSecretCipher("k", client=client)
    ct = box.encrypt("x", context=CTX_ALICE)
    (_key, stored_ctx, _pt) = client.store[next(iter(client.store))]
    assert "account_id" not in stored_ctx
    assert stored_ctx == {"workspace_id": "0", "user_id": "alice", "provider": "github"}
    # A named account yields a different, still-decryptable context.
    named = {**CTX_ALICE, "account_id": "org1"}
    assert box.decrypt(box.encrypt("y", context=named), context=named) == "y"
    assert box.decrypt(ct, context=named) is None


def test_corrupt_ciphertext_returns_none() -> None:
    box = _cipher()
    assert box.decrypt("not-valid-base64!!", context=CTX_ALICE) is None


def test_unknown_blob_returns_none() -> None:
    # Valid base64 but not a real KMS blob (InvalidCiphertextException) → reconnect.
    box = _cipher()
    assert box.decrypt("aGVsbG8=", context=CTX_ALICE) is None


def test_operational_error_propagates() -> None:
    # AccessDenied / disabled key are operational, not per-row: they must NOT be
    # masked as "reconnect" (which wouldn't help); they propagate.
    class _DenyingClient(_FakeKmsClient):
        def decrypt(self, **kwargs: Any) -> Any:
            raise ClientError(
                {"Error": {"Code": "AccessDeniedException", "Message": "no"}}, "Decrypt"
            )

    box = KmsSecretCipher("k", client=_DenyingClient())
    ct = box.encrypt("x", context=CTX_ALICE)
    with pytest.raises(ClientError):
        box.decrypt(ct, context=CTX_ALICE)


def test_build_secret_cipher_disabled_without_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(CREDENTIAL_KMS_KEY_ENV_VAR, raising=False)
    assert build_secret_cipher() is None


def test_build_secret_cipher_disabled_with_whitespace_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(CREDENTIAL_KMS_KEY_ENV_VAR, "   \t\n")
    assert build_secret_cipher() is None


def test_build_secret_cipher_from_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(CREDENTIAL_KMS_KEY_ENV_VAR, "arn:aws:kms:us-east-1:1:key/abc")
    cipher = build_secret_cipher()
    assert isinstance(cipher, KmsSecretCipher)


# ── Envelope encryption (secrets over the 4096-byte KMS Encrypt cap) ────────


def _tamper_envelope_field(ciphertext: str, field: str) -> str:
    """Flip one byte of a base64 envelope header field, keeping the format valid."""
    assert ciphertext.startswith("osenv1:")
    header = json.loads(base64.urlsafe_b64decode(ciphertext.removeprefix("osenv1:")))
    raw = bytearray(base64.b64decode(header[field]))
    raw[0] ^= 0xFF
    header[field] = base64.b64encode(bytes(raw)).decode("ascii")
    encoded = base64.urlsafe_b64encode(json.dumps(header).encode()).decode("ascii")
    return f"osenv1:{encoded}"


def test_large_secret_roundtrip_and_kms_only_sees_data_key() -> None:
    # 64 KiB secret: the fake enforces the real 4096-byte KMS Encrypt cap, so
    # this only passes if KMS wraps the 32-byte data key, never the plaintext.
    client = _FakeKmsClient()
    box = KmsSecretCipher("k", client=client)
    secret = "s" * (64 * 1024)
    ct = box.encrypt(secret, context=CTX_ALICE)
    assert ct.startswith("osenv1:")
    assert box.decrypt(ct, context=CTX_ALICE) == secret
    assert client.plaintext_lengths == [32]


def test_small_secret_uses_envelope_too() -> None:
    box = _cipher()
    ct = box.encrypt("small", context=CTX_ALICE)
    assert ct.startswith("osenv1:")
    assert box.decrypt(ct, context=CTX_ALICE) == "small"
    assert box.decrypt(ct, context=CTX_BOB) is None


def test_legacy_direct_kms_ciphertext_still_decrypts() -> None:
    # Pre-envelope rows are the raw KMS blob, base64 — construct one the old way.
    client = _FakeKmsClient()
    box = KmsSecretCipher("k", client=client)
    response = client.encrypt(
        KeyId="k",
        Plaintext=b"legacy-secret",
        EncryptionContext={"workspace_id": "0", "user_id": "alice", "provider": "github"},
    )
    legacy = base64.b64encode(response["CiphertextBlob"]).decode("ascii")
    assert box.decrypt(legacy, context=CTX_ALICE) == "legacy-secret"
    assert box.decrypt(legacy, context=CTX_BOB) is None


@pytest.mark.parametrize("field", ["ciphertext", "nonce", "wrapped_key"])
def test_tampered_envelope_returns_none(field: str) -> None:
    box = _cipher()
    ct = box.encrypt("secret", context=CTX_ALICE)
    assert box.decrypt(_tamper_envelope_field(ct, field), context=CTX_ALICE) is None


def test_swapped_wrapped_key_returns_none() -> None:
    # Same row identity, so the swapped key unwraps — the GCM tag must still fail.
    box = _cipher()
    first = box.encrypt("first-secret", context=CTX_ALICE)
    second = box.encrypt("second-secret", context=CTX_ALICE)

    def header_of(ct: str) -> dict[str, Any]:
        return json.loads(base64.urlsafe_b64decode(ct.removeprefix("osenv1:")))

    header = header_of(first)
    header["wrapped_key"] = header_of(second)["wrapped_key"]
    swapped = "osenv1:" + base64.urlsafe_b64encode(json.dumps(header).encode()).decode("ascii")
    assert box.decrypt(swapped, context=CTX_ALICE) is None


def test_envelope_aad_binds_row_even_if_backend_ignores_context() -> None:
    # A backend that unwraps under any context must not enable row swapping:
    # the AES-GCM AAD carries the row identity.
    class _ContextIgnoringClient(_FakeKmsClient):
        def decrypt(self, *, CiphertextBlob: bytes, **kwargs: Any) -> Any:
            return {"Plaintext": self.store[CiphertextBlob][2], "KeyId": "k"}

    box = KmsSecretCipher("k", client=_ContextIgnoringClient())
    ct = box.encrypt("alice-secret", context=CTX_ALICE)
    assert box.decrypt(ct, context=CTX_ALICE) == "alice-secret"
    assert box.decrypt(ct, context=CTX_BOB) is None


def test_corrupt_envelope_returns_none() -> None:
    box = _cipher()
    assert box.decrypt("osenv1:not-valid!!", context=CTX_ALICE) is None
    empty_header = "osenv1:" + base64.urlsafe_b64encode(b"{}").decode("ascii")
    assert box.decrypt(empty_header, context=CTX_ALICE) is None
