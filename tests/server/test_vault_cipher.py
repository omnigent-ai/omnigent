"""Verify the ``SecretCipher`` PORT works for BOTH AWS KMS and Vault Transit.

One behavioral contract, parametrized over two backends:
  - ``KmsSecretCipher`` with an in-memory fake KMS client (no AWS), and
  - ``VaultSecretCipher`` against a live Vault dev server (localhost:8200).

If both pass the same assertions, the port abstraction genuinely generalizes
rather than being KMS-shaped. The Vault params skip cleanly when no dev server
is reachable. Requires a Transit key created with ``derived=true``.
"""

from __future__ import annotations

import base64
import json
import os
from types import SimpleNamespace
from typing import Any

import pytest
from botocore.exceptions import ClientError

from omnigent.stores.credential_store.secret_cipher import (
    CREDENTIAL_CIPHER_ENV_VAR,
    CREDENTIAL_KMS_KEY_ENV_VAR,
    KmsSecretCipher,
    SecretCipher,
    build_secret_cipher,
)
from omnigent.stores.credential_store.vault_cipher import (
    CREDENTIAL_VAULT_KEY_ENV_VAR,
    VaultSecretCipher,
)

CTX_ALICE = {"workspace_id": "0", "user_id": "alice", "provider": "github", "account_id": ""}
CTX_BOB = {"workspace_id": "0", "user_id": "bob", "provider": "github", "account_id": ""}

VAULT_ADDR = os.environ.get("VAULT_ADDR", "http://127.0.0.1:8200")
VAULT_TOKEN = os.environ.get("VAULT_TOKEN", "devroot")
VAULT_KEY = os.environ.get("OMNIGENT_CREDENTIAL_VAULT_KEY", "omnigent-cred")


class _FakeKmsClient:
    """In-memory KMS stand-in: decrypt succeeds only under the same context."""

    def __init__(self) -> None:
        self.store: dict[bytes, tuple[str, dict[str, str], bytes]] = {}
        self._n = 0

    def encrypt(self, *, KeyId: str, Plaintext: bytes, EncryptionContext: dict[str, str]) -> Any:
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
                {"Error": {"Code": "InvalidCiphertextException", "Message": "mismatch"}}, "Decrypt"
            )
        return {"Plaintext": entry[2], "KeyId": entry[0]}


def _make_kms() -> SecretCipher:
    return KmsSecretCipher("alias/omnigent-credentials", client=_FakeKmsClient())


def _make_vault() -> SecretCipher:
    hvac = pytest.importorskip("hvac")
    client = hvac.Client(url=VAULT_ADDR, token=VAULT_TOKEN)
    try:
        ok = client.is_authenticated()
    except Exception:
        ok = False
    if not ok:
        pytest.skip("no live Vault dev server at VAULT_ADDR")
    return VaultSecretCipher(VAULT_KEY, client=client)


@pytest.fixture(params=["kms", "vault"])
def cipher(request: pytest.FixtureRequest) -> SecretCipher:
    return _make_kms() if request.param == "kms" else _make_vault()


def test_satisfies_port(cipher: SecretCipher) -> None:
    # The whole point: both backends satisfy the SAME runtime-checkable port.
    assert isinstance(cipher, SecretCipher)


def test_roundtrip(cipher: SecretCipher) -> None:
    ct = cipher.encrypt("ghu_secret_token", context=CTX_ALICE)
    assert ct != "ghu_secret_token"
    assert cipher.decrypt(ct, context=CTX_ALICE) == "ghu_secret_token"


def test_wrong_context_returns_none(cipher: SecretCipher) -> None:
    # A secret encrypted for one identity can't be read under another's.
    ct = cipher.encrypt("ghu_alice", context=CTX_ALICE)
    assert cipher.decrypt(ct, context=CTX_BOB) is None


def test_context_is_required(cipher: SecretCipher) -> None:
    with pytest.raises(TypeError):
        cipher.encrypt("x")  # type: ignore[call-arg]


def test_named_account_is_distinct(cipher: SecretCipher) -> None:
    # account_id="" is dropped; a named account is a different, still-usable context.
    named = {**CTX_ALICE, "account_id": "org1"}
    assert cipher.decrypt(cipher.encrypt("y", context=named), context=named) == "y"
    ct_default = cipher.encrypt("x", context=CTX_ALICE)
    assert cipher.decrypt(ct_default, context=named) is None


def test_corrupt_ciphertext_returns_none(cipher: SecretCipher) -> None:
    assert cipher.decrypt("not-a-real-ciphertext!!", context=CTX_ALICE) is None


def test_vault_key_repoint_propagates() -> None:
    """A store-wide key repoint must RAISE, not soft-fail to None.

    The ciphertext carries its encrypting key's name, so decrypting under a
    different configured key (``OMNIGENT_CREDENTIAL_VAULT_KEY`` repointed — whether
    or not the new key exists) is detected as store-wide and raises *before* Transit
    is called, so it never masks as a per-user reconnect (which would re-encrypt
    under the wrong key). This is the repointed-existing-key case a substring-only
    heuristic could not catch — both it and a wrong context surface as Transit's
    ``message authentication failed``.
    """
    client = pytest.importorskip("hvac").Client(url=VAULT_ADDR, token=VAULT_TOKEN)
    try:
        ok = client.is_authenticated()
    except Exception:
        ok = False
    if not ok:
        pytest.skip("no live Vault dev server at VAULT_ADDR")
    ct = VaultSecretCipher(VAULT_KEY, client=client).encrypt("t", context=CTX_ALICE)
    repointed = VaultSecretCipher(f"{VAULT_KEY}-other", client=client)
    with pytest.raises(ValueError):
        repointed.decrypt(ct, context=CTX_ALICE)


# ── build_secret_cipher: per-server backend selection ──────────────────────
# These exercise the dispatch only; constructing a cipher reads env (no SDK call
# and no network), so no live Vault or AWS is needed.


def _clear_backend_env(mp: pytest.MonkeyPatch) -> None:
    for var in (
        CREDENTIAL_CIPHER_ENV_VAR,
        CREDENTIAL_KMS_KEY_ENV_VAR,
        CREDENTIAL_VAULT_KEY_ENV_VAR,
    ):
        mp.delenv(var, raising=False)


def test_explicit_selector_picks_backend(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_backend_env(monkeypatch)
    monkeypatch.setenv(CREDENTIAL_CIPHER_ENV_VAR, "vault")
    monkeypatch.setenv(CREDENTIAL_VAULT_KEY_ENV_VAR, "omnigent-cred")
    assert isinstance(build_secret_cipher(), VaultSecretCipher)


def test_explicit_selector_requires_its_key(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_backend_env(monkeypatch)
    monkeypatch.setenv(CREDENTIAL_CIPHER_ENV_VAR, "vault")  # selected, but no vault key
    with pytest.raises(ValueError):
        build_secret_cipher()


def test_unknown_selector_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_backend_env(monkeypatch)
    monkeypatch.setenv(CREDENTIAL_CIPHER_ENV_VAR, "bogus")
    with pytest.raises(ValueError):
        build_secret_cipher()


def test_autodetect_single_then_ambiguous(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_backend_env(monkeypatch)
    assert build_secret_cipher() is None  # none configured → disabled
    monkeypatch.setenv(CREDENTIAL_VAULT_KEY_ENV_VAR, "omnigent-cred")
    assert isinstance(build_secret_cipher(), VaultSecretCipher)  # single → that one
    monkeypatch.setenv(CREDENTIAL_KMS_KEY_ENV_VAR, "alias/x")
    with pytest.raises(ValueError):  # both + no selector → ambiguous, no silent precedence
        build_secret_cipher()


# ── Envelope encryption against a FAKE Vault Transit client (no server) ─────


class _FakeTransit:
    """In-memory Transit stand-in: decrypt succeeds only under the same
    key name and derived context, else raises hvac's ``InvalidRequest`` with
    the ``message authentication failed`` Transit reports for a MAC failure."""

    def __init__(self) -> None:
        self.store: dict[str, tuple[str, str, str]] = {}
        self.plaintext_lengths: list[int] = []
        self._n = 0

    def encrypt_data(
        self, *, name: str, mount_point: str, plaintext: str, context: str
    ) -> dict[str, Any]:
        self.plaintext_lengths.append(len(base64.b64decode(plaintext)))
        self._n += 1
        ciphertext = f"vault:v1:fake-{self._n}"
        self.store[ciphertext] = (name, context, plaintext)
        return {"data": {"ciphertext": ciphertext}}

    def decrypt_data(
        self, *, name: str, mount_point: str, ciphertext: str, context: str
    ) -> dict[str, Any]:
        import hvac.exceptions as vexc

        entry = self.store.get(ciphertext)
        if entry is None or entry[0] != name or entry[1] != context:
            raise vexc.InvalidRequest("message authentication failed")
        return {"data": {"plaintext": entry[2]}}


def _make_fake_vault(key_name: str = "cred-key") -> tuple[VaultSecretCipher, _FakeTransit]:
    pytest.importorskip("hvac")  # decrypt imports hvac.exceptions for error typing
    transit = _FakeTransit()
    client = SimpleNamespace(secrets=SimpleNamespace(transit=transit))
    return VaultSecretCipher(key_name, client=client), transit


def _tamper_envelope_field(ciphertext: str, field: str) -> str:
    """Flip one byte of a base64 envelope header field, keeping the format valid."""
    assert ciphertext.startswith("osenv1:")
    header = json.loads(base64.urlsafe_b64decode(ciphertext.removeprefix("osenv1:")))
    raw = bytearray(base64.b64decode(header[field]))
    raw[0] ^= 0xFF
    header[field] = base64.b64encode(bytes(raw)).decode("ascii")
    encoded = base64.urlsafe_b64encode(json.dumps(header).encode()).decode("ascii")
    return f"osenv1:{encoded}"


def test_fake_vault_large_secret_roundtrip_and_transit_only_sees_data_key() -> None:
    cipher, transit = _make_fake_vault()
    secret = "s" * (64 * 1024)
    ct = cipher.encrypt(secret, context=CTX_ALICE)
    assert ct.startswith("osenv1:")
    assert cipher.decrypt(ct, context=CTX_ALICE) == secret
    assert cipher.decrypt(ct, context=CTX_BOB) is None
    assert transit.plaintext_lengths == [32]


def test_fake_vault_small_secret_roundtrip() -> None:
    cipher, _transit = _make_fake_vault()
    ct = cipher.encrypt("small", context=CTX_ALICE)
    assert ct.startswith("osenv1:")
    assert cipher.decrypt(ct, context=CTX_ALICE) == "small"


def test_fake_vault_legacy_osvault_ciphertext_still_decrypts() -> None:
    # Pre-envelope rows: direct Transit encryption, ``osvault:<key>:<transit>``.
    cipher, transit = _make_fake_vault()
    from omnigent.stores.credential_store.vault_cipher import _context_b64

    resp = transit.encrypt_data(
        name="cred-key",
        mount_point="transit",
        plaintext=base64.b64encode(b"legacy-secret").decode("ascii"),
        context=_context_b64(CTX_ALICE),
    )
    key_b64 = base64.urlsafe_b64encode(b"cred-key").decode("ascii")
    legacy = f"osvault:{key_b64}:{resp['data']['ciphertext']}"
    assert cipher.decrypt(legacy, context=CTX_ALICE) == "legacy-secret"
    assert cipher.decrypt(legacy, context=CTX_BOB) is None


@pytest.mark.parametrize("field", ["ciphertext", "nonce"])
def test_fake_vault_tampered_envelope_returns_none(field: str) -> None:
    cipher, _transit = _make_fake_vault()
    ct = cipher.encrypt("secret", context=CTX_ALICE)
    assert cipher.decrypt(_tamper_envelope_field(ct, field), context=CTX_ALICE) is None


def test_fake_vault_tampered_or_swapped_wrapped_key_returns_none() -> None:
    cipher, _transit = _make_fake_vault()
    first = cipher.encrypt("first-secret", context=CTX_ALICE)
    second = cipher.encrypt("second-secret", context=CTX_ALICE)

    def header_of(ct: str) -> dict[str, Any]:
        return json.loads(base64.urlsafe_b64decode(ct.removeprefix("osenv1:")))

    def with_wrapped_key(ct: str, wrapped_key: str) -> str:
        header = header_of(ct)
        header["wrapped_key"] = wrapped_key
        return "osenv1:" + base64.urlsafe_b64encode(json.dumps(header).encode()).decode("ascii")

    # Unknown Transit ciphertext -> MAC failure -> None.
    assert cipher.decrypt(with_wrapped_key(first, "vault:v1:fake-999"), context=CTX_ALICE) is None
    # Same row identity, so the swapped key unwraps — the GCM tag must still fail.
    swapped = with_wrapped_key(first, header_of(second)["wrapped_key"])
    assert cipher.decrypt(swapped, context=CTX_ALICE) is None


def test_fake_vault_key_repoint_raises_before_transit() -> None:
    cipher, transit = _make_fake_vault()
    ct = cipher.encrypt("secret", context=CTX_ALICE)
    client = SimpleNamespace(secrets=SimpleNamespace(transit=transit))
    repointed = VaultSecretCipher("other-key", client=client)
    with pytest.raises(ValueError):
        repointed.decrypt(ct, context=CTX_ALICE)


def test_fake_vault_corrupt_envelope_returns_none() -> None:
    cipher, _transit = _make_fake_vault()
    assert cipher.decrypt("osenv1:not-valid!!", context=CTX_ALICE) is None
    empty_header = "osenv1:" + base64.urlsafe_b64encode(b"{}").decode("ascii")
    assert cipher.decrypt(empty_header, context=CTX_ALICE) is None
