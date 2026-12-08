"""Tests for LocalArtifactStore."""

from __future__ import annotations

import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from omnigent.stores.artifact_store import local as local_module
from omnigent.stores.artifact_store.local import LocalArtifactStore


@pytest.fixture()
def store(tmp_path):
    return LocalArtifactStore(str(tmp_path / "artifacts"))


# ── put / get round-trip ────────────────────────────────────


def test_put_and_get(store):
    store.put("abc123", b"hello world")
    assert store.get("abc123") == b"hello world"


def test_put_overwrites(store):
    store.put("k", b"first")
    store.put("k", b"second")
    assert store.get("k") == b"second"


def test_put_empty_bytes(store):
    store.put("empty", b"")
    assert store.get("empty") == b""


def test_put_binary_data(store):
    data = bytes(range(256))
    store.put("bin", data)
    assert store.get("bin") == data


# ── nested keys ─────────────────────────────────────────────


def test_nested_key_put_get(store):
    store.put("agents/abc/bundle.tar", b"bundle-data")
    assert store.get("agents/abc/bundle.tar") == b"bundle-data"


def test_nested_key_exists(store):
    store.put("a/b/c", b"deep")
    assert store.exists("a/b/c")
    assert not store.exists("a/b/d")


def test_nested_key_delete(store):
    store.put("x/y", b"data")
    store.delete("x/y")
    assert not store.exists("x/y")


# ── get errors ──────────────────────────────────────────────


def test_get_missing_raises_key_error(store):
    with pytest.raises(KeyError, match=r"no-such-key"):
        store.get("no-such-key")


# ── delete ──────────────────────────────────────────────────


def test_delete_removes_blob(store):
    store.put("to-delete", b"data")
    store.delete("to-delete")
    assert not store.exists("to-delete")


def test_delete_missing_is_noop(store):
    store.delete("nonexistent")


# ── exists ──────────────────────────────────────────────────


def test_exists_true(store):
    store.put("present", b"x")
    assert store.exists("present")


def test_exists_false(store):
    assert not store.exists("absent")


# ── root directory creation ─────────────────────────────────


def test_creates_root_on_init(tmp_path):
    root = tmp_path / "deep" / "nested" / "dir"
    assert not root.exists()
    LocalArtifactStore(str(root))
    assert root.is_dir()


# ── key validation ──────────────────────────────────────────


@pytest.mark.parametrize(
    "bad_key",
    [
        "",
        "..",
        "../etc/passwd",
        "foo\\bar",
        "a/../b",
        "valid/../../escape",
        "/absolute/path",
        "C:/windows/drive",
    ],
)
def test_rejects_invalid_keys(store, bad_key):
    with pytest.raises(ValueError, match=r"invalid artifact key|escapes root"):
        store.put(bad_key, b"x")


def test_all_methods_validate_keys(store):
    """Every public method rejects bad keys (all go through _resolve)."""
    for method, args in [
        (store.get, ("",)),
        (store.delete, ("..",)),
        (store.exists, ("a/../b",)),
    ]:
        with pytest.raises(ValueError):
            method(*args)


# ── symlink traversal ──────────────────────────────────────


def test_rejects_symlink_escape(tmp_path):
    root = tmp_path / "artifacts"
    store = LocalArtifactStore(str(root))

    # Create a symlink inside root that points outside
    escape_target = tmp_path / "secret"
    escape_target.write_bytes(b"sensitive")
    (root / "evil-link").symlink_to(escape_target)

    with pytest.raises(ValueError, match=r"escapes root directory"):
        store.get("evil-link")


def test_allows_symlink_that_stays_inside_root(tmp_path):
    root = tmp_path / "artifacts"
    store = LocalArtifactStore(str(root))
    (root / "real").mkdir()
    (root / "alias").symlink_to(root / "real")

    store.put("alias/blob.bin", b"data")

    assert (root / "real" / "blob.bin").read_bytes() == b"data"


# ── concurrent writers ─────────────────────────────────────


def test_concurrent_puts_of_one_key_leave_one_complete_blob(tmp_path):
    root = tmp_path / "artifacts"
    store = LocalArtifactStore(str(root))
    payloads = [bytes([writer]) * 4096 for writer in range(6)]

    def write_repeatedly(payload: bytes) -> None:
        for _ in range(40):
            store.put("agents/shared/bundle.tar.gz", payload)
            assert store.get("agents/shared/bundle.tar.gz") in payloads

    with ThreadPoolExecutor(max_workers=len(payloads)) as pool:
        for future in [pool.submit(write_repeatedly, payload) for payload in payloads]:
            future.result()

    assert [path.name for path in (root / "agents" / "shared").iterdir()] == ["bundle.tar.gz"]


def test_plain_keys_do_not_depend_on_path_resolution(tmp_path, monkeypatch):
    """A file mid-replace can resolve to an unexpanded spelling on Windows; keys skip resolve()."""
    store = LocalArtifactStore(str(tmp_path / "artifacts"))

    def resolve_elsewhere(self: Path, strict: bool = False) -> Path:
        return tmp_path / "unexpanded" / self.name

    monkeypatch.setattr(Path, "resolve", resolve_elsewhere)

    store.put("agents/agent_a/bundle.tar.gz", b"bundle")

    assert store.get("agents/agent_a/bundle.tar.gz") == b"bundle"


@pytest.mark.parametrize("windows", [True, False])
def test_replace_waits_out_a_windows_sharing_violation(store, monkeypatch, windows):
    real_replace = os.replace
    attempts: list[str] = []

    def busy_then_replace(source, target):
        attempts.append(str(target))
        if len(attempts) < 3:
            raise PermissionError(13, "The process cannot access the file")
        real_replace(source, target)

    monkeypatch.setattr(local_module, "IS_WINDOWS", windows)
    monkeypatch.setattr(local_module.os, "replace", busy_then_replace)
    monkeypatch.setattr(local_module, "_SHARING_RETRY_SECONDS", 0)

    if windows:
        store.put("key.bin", b"data")
        assert store.get("key.bin") == b"data"
        assert len(attempts) == 3
    else:
        with pytest.raises(PermissionError):
            store.put("key.bin", b"data")
        assert len(attempts) == 1
        assert not store.exists("key.bin")
