"""Tests for the GitHub connection store (encrypted at rest)."""

from __future__ import annotations

import pytest

from omnigent.connections.github import GithubConnectionStore, build_github_connection
from omnigent.server.github_app import GITHUB_TOKEN_IMPORT_ENV, GitHubTokenSet


class SecretBox:  # test double for the KMS SecretCipher: key- and context-bound
    def __init__(self, key: str) -> None:
        self._key = key

    def encrypt(self, plaintext: str, *, context) -> str:
        import base64
        import json

        return base64.b64encode(
            json.dumps({"k": self._key, "c": dict(context), "p": plaintext}).encode()
        ).decode("ascii")

    def decrypt(self, ciphertext: str, *, context):
        import base64
        import json

        try:
            d = json.loads(base64.b64decode(ciphertext.encode("ascii")))
        except ValueError:
            return None
        return d["p"] if d["k"] == self._key and d["c"] == dict(context) else None


def _store(db_uri: str) -> GithubConnectionStore:
    return GithubConnectionStore(db_uri, SecretBox("enc-key"))


def _tokens(access: str = "ghu_a", refresh: str | None = "ghr_a") -> GitHubTokenSet:
    return GitHubTokenSet(
        access_token=access,
        refresh_token=refresh,
        expires_at=1000,
        refresh_token_expires_at=2000,
        scopes="repo",
    )


def test_upsert_and_get_with_tokens(db_uri: str) -> None:
    store = _store(db_uri)
    store.upsert("alice@example.com", github_login="alice", github_user_id=7, tokens=_tokens())

    meta = store.get("alice@example.com")
    assert meta is not None
    assert meta.github_login == "alice"
    assert meta.github_user_id == 7
    # Default view hides tokens.
    assert meta.access_token is None
    assert meta.refresh_token is None

    full = store.get("alice@example.com", with_tokens=True)
    assert full is not None
    assert full.access_token == "ghu_a"
    assert full.refresh_token == "ghr_a"
    # Decrypted tokens never show in the connection's repr.
    assert "ghu_a" not in repr(full)
    assert "ghr_a" not in repr(full)


def test_tokens_are_encrypted_at_rest(db_uri: str) -> None:
    """A store with a different key cannot read the tokens back."""
    _store(db_uri).upsert(
        "bob@example.com", github_login="bob", github_user_id=1, tokens=_tokens()
    )
    other = GithubConnectionStore(db_uri, SecretBox("different-key"))
    conn = other.get("bob@example.com", with_tokens=True)
    assert conn is not None
    # Wrong key → decrypt fails softly to None (needs reconnect), not a crash.
    assert conn.access_token is None


def test_upsert_overwrites_preserving_created_at(db_uri: str) -> None:
    store = _store(db_uri)
    store.upsert("alice", github_login="alice", github_user_id=7, tokens=_tokens("ghu_1"))
    first = store.get("alice", with_tokens=True)
    assert first is not None
    store.upsert("alice", github_login="alice2", github_user_id=9, tokens=_tokens("ghu_2"))
    second = store.get("alice", with_tokens=True)
    assert second is not None
    assert second.github_login == "alice2"
    assert second.github_user_id == 9
    assert second.access_token == "ghu_2"
    assert second.created_at == first.created_at


def test_update_tokens(db_uri: str) -> None:
    store = _store(db_uri)
    store.upsert("alice", github_login="alice", github_user_id=7, tokens=_tokens("ghu_old"))
    store.update_tokens("alice", _tokens("ghu_fresh", refresh="ghr_fresh"))
    conn = store.get("alice", with_tokens=True)
    assert conn is not None
    assert conn.access_token == "ghu_fresh"
    assert conn.refresh_token == "ghr_fresh"


def test_delete(db_uri: str) -> None:
    store = _store(db_uri)
    store.upsert("alice", github_login="alice", github_user_id=7, tokens=_tokens())
    assert store.delete("alice") is True
    assert store.get("alice") is None
    assert store.delete("alice") is False


def test_null_refresh_token(db_uri: str) -> None:
    store = _store(db_uri)
    store.upsert("alice", github_login="alice", github_user_id=7, tokens=_tokens(refresh=None))
    conn = store.get("alice", with_tokens=True)
    assert conn is not None
    assert conn.refresh_token is None


def test_upsert_records_source_and_refresh_keeps_it(db_uri: str) -> None:
    store = _store(db_uri)
    store.upsert(
        "alice@example.com",
        github_login="octocat",
        github_user_id=7,
        tokens=_tokens("gho_a", None),
        source="gh_cli",
    )
    store.update_tokens("alice@example.com", _tokens("gho_b", None))
    conn = store.get("alice@example.com", with_tokens=True)
    assert conn is not None
    assert conn.source == "gh_cli"
    assert conn.access_token == "gho_b"


def test_build_github_connection_wiring(
    db_uri: str, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    import omnigent.stores.credential_store as credential_store

    for name in (
        "OMNIGENT_GITHUB_APP_CLIENT_ID",
        "OMNIGENT_GITHUB_APP_CLIENT_SECRET",
        GITHUB_TOKEN_IMPORT_ENV,
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(credential_store, "build_secret_cipher", lambda: SecretBox("enc-key"))
    assert build_github_connection(db_uri) == (None, None)

    monkeypatch.setenv(GITHUB_TOKEN_IMPORT_ENV, "1")
    config, store = build_github_connection(db_uri)
    assert config is None
    assert isinstance(store, GithubConnectionStore)

    monkeypatch.setattr(credential_store, "build_secret_cipher", lambda: None)
    assert build_github_connection(db_uri) == (None, None)
    assert "GitHub connections are configured but disabled" in caplog.text
