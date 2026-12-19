from __future__ import annotations

from pathlib import Path

from cryptography.fernet import Fernet
from omnigent_slack.tokens import EncryptedTokenStore, TokenStore


async def _store(tmp_path: Path) -> TokenStore:
    store = EncryptedTokenStore(tmp_path / "t.sqlite3", Fernet.generate_key().decode())
    await store.initialize()
    return store


async def test_put_get_round_trip(tmp_path: Path) -> None:
    store = await _store(tmp_path)
    await store.put("T1", "U1", "http://s", access_token="at", refresh_token="rt")
    rec = await store.get("T1", "U1", "http://s")
    assert rec is not None
    assert rec.access_token == "at"
    assert rec.refresh_token == "rt"


async def test_tokens_are_encrypted_at_rest(tmp_path: Path) -> None:
    """The raw SQLite bytes must not contain the plaintext token."""
    import aiosqlite

    path = tmp_path / "t.sqlite3"
    store = EncryptedTokenStore(path, Fernet.generate_key().decode())
    await store.initialize()
    await store.put("T1", "U1", "http://s", access_token="SECRET-AT", refresh_token="SECRET-RT")

    async with aiosqlite.connect(path) as db:
        cursor = await db.execute("SELECT access_token_enc, refresh_token_enc FROM oauth_tokens")
        row = await cursor.fetchone()
        await cursor.close()
    assert b"SECRET-AT" not in row[0]
    assert b"SECRET-RT" not in row[1]


async def test_scoped_by_server(tmp_path: Path) -> None:
    store = await _store(tmp_path)
    await store.put("T1", "U1", "http://a", access_token="a", refresh_token="ra")
    await store.put("T1", "U1", "http://b", access_token="b", refresh_token="rb")
    assert (await store.get("T1", "U1", "http://a")).access_token == "a"
    assert (await store.get("T1", "U1", "http://b")).access_token == "b"


async def test_delete(tmp_path: Path) -> None:
    store = await _store(tmp_path)
    await store.put("T1", "U1", "http://s", access_token="at", refresh_token="rt")
    await store.delete("T1", "U1", "http://s")
    assert await store.get("T1", "U1", "http://s") is None


async def test_list_for_user(tmp_path: Path) -> None:
    """list_for_user returns every (server, record) for a user, only theirs."""
    store = await _store(tmp_path)
    await store.put("T1", "U1", "http://a", access_token="a", refresh_token="ra")
    await store.put("T1", "U1", "http://b", access_token="b", refresh_token="rb")
    await store.put("T1", "U2", "http://a", access_token="c", refresh_token="rc")

    got = {server: rec.access_token for server, rec in await store.list_for_user("T1", "U1")}
    assert got == {"http://a": "a", "http://b": "b"}


async def test_wrong_key_yields_none(tmp_path: Path) -> None:
    """A rotated/incorrect key returns None rather than crashing."""
    path = tmp_path / "t.sqlite3"
    store = EncryptedTokenStore(path, Fernet.generate_key().decode())
    await store.initialize()
    await store.put("T1", "U1", "http://s", access_token="at", refresh_token="rt")

    other = EncryptedTokenStore(path, Fernet.generate_key().decode())
    assert await other.get("T1", "U1", "http://s") is None


async def test_in_memory_store_round_trip_and_scoping() -> None:
    """The no-key fallback stores tokens in memory with the same interface."""
    from omnigent_slack.tokens import InMemoryTokenStore

    store = InMemoryTokenStore()
    await store.initialize()
    await store.put("T1", "U1", "http://s/", access_token="at", refresh_token="rt")
    # Trailing slash is normalized like the encrypted store.
    rec = await store.get("T1", "U1", "http://s")
    assert rec is not None and rec.access_token == "at"
    # Scoped per server, and delete works.
    assert await store.get("T1", "U1", "http://other") is None
    await store.delete("T1", "U1", "http://s")
    assert await store.get("T1", "U1", "http://s") is None


async def _raw_row(path: Path) -> tuple[bytes, bytes, int]:
    import aiosqlite

    async with aiosqlite.connect(path) as db:
        cursor = await db.execute(
            "SELECT access_token_enc, refresh_token_enc, updated_at FROM oauth_tokens"
        )
        row = await cursor.fetchone()
        await cursor.close()
    return bytes(row[0]), bytes(row[1]), row[2]


async def _overwrite_row(path: Path, access_enc: bytes, refresh_enc: bytes) -> None:
    import aiosqlite

    async with aiosqlite.connect(path) as db:
        await db.execute(
            "UPDATE oauth_tokens SET access_token_enc = ?, refresh_token_enc = ?",
            (access_enc, refresh_enc),
        )
        await db.commit()


async def test_new_writes_use_versioned_aes_gcm_not_fernet(tmp_path: Path) -> None:
    path = tmp_path / "t.sqlite3"
    store = EncryptedTokenStore(path, Fernet.generate_key().decode())
    await store.initialize()
    await store.put("T1", "U1", "http://s", access_token="at", refresh_token="rt")
    access_enc, refresh_enc, _ = await _raw_row(path)
    for blob in (access_enc, refresh_enc):
        assert blob.startswith(b"v2:")
        assert not blob.startswith(b"gAAAAA")
    # Fresh random nonce each time: same plaintext yields different ciphertext.
    await store.put("T1", "U1", "http://s", access_token="at", refresh_token="rt")
    assert (await _raw_row(path))[0] != access_enc


async def test_legacy_fernet_row_is_readable_and_migrated_on_get(tmp_path: Path) -> None:
    path = tmp_path / "t.sqlite3"
    key = Fernet.generate_key()
    store = EncryptedTokenStore(path, key.decode())
    await store.initialize()
    await store.put("T1", "U1", "http://s", access_token="x", refresh_token="x")
    legacy = Fernet(key)
    await _overwrite_row(path, legacy.encrypt(b"old-at"), legacy.encrypt(b"old-rt"))
    updated_at = (await _raw_row(path))[2]

    rec = await store.get("T1", "U1", "http://s")
    assert rec is not None
    assert (rec.access_token, rec.refresh_token) == ("old-at", "old-rt")

    access_enc, refresh_enc, migrated_updated_at = await _raw_row(path)
    assert access_enc.startswith(b"v2:") and refresh_enc.startswith(b"v2:")
    assert migrated_updated_at == updated_at
    again = await store.get("T1", "U1", "http://s")
    assert again is not None and again.access_token == "old-at"


async def test_legacy_row_with_wrong_key_yields_none(tmp_path: Path) -> None:
    path = tmp_path / "t.sqlite3"
    store = EncryptedTokenStore(path, Fernet.generate_key().decode())
    await store.initialize()
    await store.put("T1", "U1", "http://s", access_token="x", refresh_token="x")
    foreign = Fernet(Fernet.generate_key())
    await _overwrite_row(path, foreign.encrypt(b"at"), foreign.encrypt(b"rt"))
    assert await store.get("T1", "U1", "http://s") is None


async def test_tampered_ciphertext_yields_none(tmp_path: Path) -> None:
    path = tmp_path / "t.sqlite3"
    store = EncryptedTokenStore(path, Fernet.generate_key().decode())
    await store.initialize()
    await store.put("T1", "U1", "http://s", access_token="at", refresh_token="rt")
    access_enc, refresh_enc, _ = await _raw_row(path)
    flipped = access_enc[:-1] + bytes([access_enc[-1] ^ 1])
    await _overwrite_row(path, flipped, refresh_enc)
    assert await store.get("T1", "U1", "http://s") is None
    assert await store.list_for_user("T1", "U1") == []


async def test_ciphertext_cannot_be_swapped_between_rows(tmp_path: Path) -> None:
    import aiosqlite

    path = tmp_path / "t.sqlite3"
    store = EncryptedTokenStore(path, Fernet.generate_key().decode())
    await store.initialize()
    await store.put("T1", "U1", "http://s", access_token="a1", refresh_token="r1")
    await store.put("T1", "U2", "http://s", access_token="a2", refresh_token="r2")
    async with aiosqlite.connect(path) as db:
        cursor = await db.execute(
            "SELECT access_token_enc, refresh_token_enc FROM oauth_tokens WHERE user_id = 'U1'"
        )
        victim = await cursor.fetchone()
        await cursor.close()
        await db.execute(
            "UPDATE oauth_tokens SET access_token_enc = ?, refresh_token_enc = ? "
            "WHERE user_id = 'U2'",
            victim,
        )
        await db.commit()
    assert await store.get("T1", "U2", "http://s") is None


def test_invalid_key_still_rejected(tmp_path: Path) -> None:
    import pytest

    with pytest.raises(ValueError):
        EncryptedTokenStore(tmp_path / "t.sqlite3", "not-a-valid-key")
