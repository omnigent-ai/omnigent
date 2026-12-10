"""Tests for the AWS KMS-backed at-rest secret cipher.

These use an in-memory fake KMS client (no AWS, no moto) to exercise
:class:`KmsSecretCipher`'s wrapping, encryption-context binding, and soft-fail
behaviour. Real KMS semantics are covered by the demo end-to-end verification.
"""

from __future__ import annotations

import base64
import os
from typing import Any

import pytest
from botocore.exceptions import ClientError

from omnigent.server.feature_flags import FEATURES_ENV_VAR, kms_envelope_writes_enabled
from omnigent.stores.credential_store.secret_cipher import (
    CREDENTIAL_KMS_KEY_ENV_VAR,
    KmsSecretCipher,
    SecretTooLargeError,
    build_secret_cipher,
)

CTX_ALICE = {"workspace_id": "0", "user_id": "alice", "provider": "github", "account_id": ""}
CTX_BOB = {"workspace_id": "0", "user_id": "bob", "provider": "github", "account_id": ""}


class _FakeKmsClient:
    """In-memory stand-in for boto3's KMS client.

    ``encrypt`` records ``(key_id, encryption_context, plaintext)`` under an
    opaque blob; ``decrypt`` returns the plaintext only when the *same*
    encryption context is presented, otherwise raises the ``ClientError`` KMS
    raises for a context/key mismatch.
    """

    def __init__(self) -> None:
        self.store: dict[bytes, tuple[str, dict[str, str], bytes]] = {}
        self._n = 0
        self.data_keys = 0

    def encrypt(self, *, KeyId: str, Plaintext: bytes, EncryptionContext: dict[str, str]) -> Any:
        self._n += 1
        blob = f"ct-{self._n}".encode()
        self.store[blob] = (KeyId, dict(EncryptionContext), Plaintext)
        return {"CiphertextBlob": blob, "KeyId": KeyId}

    def generate_data_key(
        self, *, KeyId: str, KeySpec: str, EncryptionContext: dict[str, str]
    ) -> Any:
        assert KeySpec == "AES_256"
        self.data_keys += 1
        key = os.urandom(32)
        blob = self.encrypt(KeyId=KeyId, Plaintext=key, EncryptionContext=EncryptionContext)
        return {"Plaintext": key, "CiphertextBlob": blob["CiphertextBlob"], "KeyId": KeyId}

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


def _cipher(client: Any | None = None) -> KmsSecretCipher:
    """A cipher over the fake KMS with envelope writes on."""
    return KmsSecretCipher(
        "alias/omnigent-credentials",
        client=client or _FakeKmsClient(),
        envelope_writes_enabled=lambda: True,
    )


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


# --- envelope encryption (secrets over the 4096-byte direct KMS limit) ------

LARGE = "x" * 16_384


def test_small_secret_keeps_direct_encrypt() -> None:
    # Up to 4096 bytes stays a single kms:Encrypt: no data key, legacy format,
    # so deployments that never store large secrets need no new permission.
    client = _FakeKmsClient()
    box = _cipher(client)
    ct = box.encrypt("y" * 4096, context=CTX_ALICE)
    assert not ct.startswith("kms-envelope-v1:")
    assert client.data_keys == 0
    assert box.decrypt(ct, context=CTX_ALICE) == "y" * 4096


def test_large_secret_roundtrips_via_envelope() -> None:
    client = _FakeKmsClient()
    box = _cipher(client)
    ct = box.encrypt(LARGE, context=CTX_ALICE)
    assert ct.startswith("kms-envelope-v1:")
    assert LARGE not in ct
    assert client.data_keys == 1
    assert box.decrypt(ct, context=CTX_ALICE) == LARGE
    # An equivalent context (other key order, empty account omitted) is the same row.
    reordered = {"provider": "github", "user_id": "alice", "workspace_id": "0"}
    assert box.decrypt(ct, context=reordered) == LARGE


def test_envelope_data_key_carries_the_row_context() -> None:
    client = _FakeKmsClient()
    box = _cipher(client)
    box.encrypt(LARGE, context=CTX_ALICE)
    (_key, stored_ctx, _pt) = client.store[next(iter(client.store))]
    assert stored_ctx == {"workspace_id": "0", "user_id": "alice", "provider": "github"}


def test_envelope_wrong_context_returns_none() -> None:
    box = _cipher()
    ct = box.encrypt(LARGE, context=CTX_ALICE)
    assert box.decrypt(ct, context=CTX_BOB) is None


def test_envelope_tampered_ciphertext_returns_none() -> None:
    box = _cipher()
    ct = box.encrypt(LARGE, context=CTX_ALICE)
    prefix, sealed = ct.rsplit(":", 1)
    raw = bytearray(base64.b64decode(sealed))
    raw[0] ^= 0x01
    assert (
        box.decrypt(f"{prefix}:{base64.b64encode(bytes(raw)).decode()}", context=CTX_ALICE) is None
    )


def test_envelope_bound_to_context_even_with_same_data_key() -> None:
    # The GCM associated data repeats the context, so even if KMS released the
    # data key under another identity the local ciphertext would not open.
    client = _FakeKmsClient()
    box = _cipher(client)
    ct = box.encrypt(LARGE, context=CTX_ALICE)
    blob = next(iter(client.store))
    key_id, _ctx, key = client.store[blob]
    client.store[blob] = (
        key_id,
        {"workspace_id": "0", "user_id": "bob", "provider": "github"},
        key,
    )
    assert box.decrypt(ct, context=CTX_BOB) is None


@pytest.mark.parametrize(
    "bad",
    [
        "kms-envelope-v1:",
        "kms-envelope-v1:a:b",
        "kms-envelope-v1:!!:!!:!!",
        "kms-envelope-v1:" + ":".join(["aGVsbG8="] * 3),  # nonce of the wrong length
        "kms-envelope-v1:" + ":".join(["aGVsbG8="] * 4),
        "kms-envelope-v1::" + base64.b64encode(b"n" * 12).decode() + ":aGVsbG8=",  # no data key
    ],
)
def test_malformed_envelope_returns_none(bad: str) -> None:
    class _UnreachableClient(_FakeKmsClient):
        def decrypt(self, **kwargs: Any) -> Any:
            raise AssertionError("a malformed envelope must not reach KMS")

    assert _cipher(_UnreachableClient()).decrypt(bad, context=CTX_ALICE) is None


@pytest.mark.parametrize("released_key_bytes", [10, 16])
def test_envelope_with_direct_ciphertext_as_data_key_returns_none(released_key_bytes: int) -> None:
    # A direct ciphertext for the same row is released by KMS but is not an
    # AES-256 data key, so the envelope is malformed rather than an error.
    box = _cipher()
    direct = box.encrypt("s" * released_key_bytes, context=CTX_ALICE)
    _data_key, nonce, sealed = box.encrypt(LARGE, context=CTX_ALICE).split(":")[1:]
    assert box.decrypt(f"kms-envelope-v1:{direct}:{nonce}:{sealed}", context=CTX_ALICE) is None


def test_legacy_direct_ciphertext_still_decrypts() -> None:
    # Rows written before envelopes existed are plain base64 KMS blobs.
    client = _FakeKmsClient()
    legacy = client.encrypt(
        KeyId="k",
        Plaintext=b"ghu_legacy",
        EncryptionContext={"workspace_id": "0", "user_id": "alice", "provider": "github"},
    )
    ct = base64.b64encode(legacy["CiphertextBlob"]).decode("ascii")
    assert KmsSecretCipher("k", client=client).decrypt(ct, context=CTX_ALICE) == "ghu_legacy"


def test_envelope_data_key_operational_error_propagates() -> None:
    class _DenyingClient(_FakeKmsClient):
        def decrypt(self, **kwargs: Any) -> Any:
            raise ClientError(
                {"Error": {"Code": "AccessDeniedException", "Message": "no"}}, "Decrypt"
            )

    box = _cipher(_DenyingClient())
    ct = box.encrypt(LARGE, context=CTX_ALICE)
    with pytest.raises(ClientError):
        box.decrypt(ct, context=CTX_ALICE)


# --- envelope write gate (off by default; reads are never gated) ------------


def test_envelope_writes_off_rejects_large_secret_without_kms_calls() -> None:
    # A cipher built without a gate behaves as it did before envelopes existed.
    client = _FakeKmsClient()
    box = KmsSecretCipher("k", client=client)
    with pytest.raises(SecretTooLargeError, match="4096 serialized bytes"):
        box.encrypt(LARGE, context=CTX_ALICE)
    assert client.store == {} and client.data_keys == 0
    small = box.encrypt("y" * 4096, context=CTX_ALICE)
    assert not small.startswith("kms-envelope-v1:") and client.data_keys == 0
    assert box.decrypt(small, context=CTX_ALICE) == "y" * 4096


def test_envelope_write_gate_is_read_live_and_never_gates_reads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The server's gate, flipped off, on and off again in one process.
    client = _FakeKmsClient()
    box = KmsSecretCipher("k", client=client, envelope_writes_enabled=kms_envelope_writes_enabled)
    monkeypatch.delenv(FEATURES_ENV_VAR, raising=False)
    with pytest.raises(SecretTooLargeError):
        box.encrypt(LARGE, context=CTX_ALICE)
    assert client.store == {} and client.data_keys == 0

    monkeypatch.setenv(FEATURES_ENV_VAR, "kms_envelope_writes")
    ct = box.encrypt(LARGE, context=CTX_ALICE)
    assert ct.startswith("kms-envelope-v1:") and client.data_keys == 1

    monkeypatch.setenv(FEATURES_ENV_VAR, "-kms_envelope_writes")
    with pytest.raises(SecretTooLargeError):
        box.encrypt(LARGE, context=CTX_ALICE)
    assert len(client.store) == 1 and client.data_keys == 1
    # Written while on, still readable with the gate off.
    assert box.decrypt(ct, context=CTX_ALICE) == LARGE


def test_build_secret_cipher_passes_the_envelope_gate(monkeypatch: pytest.MonkeyPatch) -> None:
    # The gate refuses before any KMS client exists, so no fake is needed.
    monkeypatch.setenv(CREDENTIAL_KMS_KEY_ENV_VAR, "arn:aws:kms:us-east-1:1:key/abc")
    asked: list[bool] = []
    cipher = build_secret_cipher(kms_envelope_writes_enabled=lambda: bool(asked.append(False)))
    assert cipher is not None and asked == []
    with pytest.raises(SecretTooLargeError):
        cipher.encrypt(LARGE, context=CTX_ALICE)
    assert asked == [False]
    default = build_secret_cipher()
    assert default is not None
    with pytest.raises(SecretTooLargeError):
        default.encrypt(LARGE, context=CTX_ALICE)


def test_kms_size_boundary_counts_utf8_bytes() -> None:
    from unittest.mock import Mock

    kms = Mock()
    kms.encrypt.return_value = {"CiphertextBlob": b"cipher"}
    kms.generate_data_key.return_value = {"Plaintext": b"k" * 32, "CiphertextBlob": b"dk"}
    cipher = _cipher(kms)
    # Exactly 4096 UTF-8 bytes still fits a direct kms:Encrypt.
    cipher.encrypt("\u00e9" * 2048, context={"user_id": "alice"})
    assert len(kms.encrypt.call_args.kwargs["Plaintext"]) == 4096
    kms.generate_data_key.assert_not_called()
    kms.encrypt.reset_mock()
    # One more character (4098 bytes) switches to an envelope instead of failing.
    assert cipher.encrypt("\u00e9" * 2049, context={"user_id": "alice"}).startswith(
        "kms-envelope-v1:"
    )
    kms.encrypt.assert_not_called()
    kms.generate_data_key.assert_called_once()
