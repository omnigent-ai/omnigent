"""Sandboxed runner downloads stay off masked paths even when the helper's reply is forged."""

from __future__ import annotations

import asyncio
import os
import shutil
from pathlib import Path
from types import SimpleNamespace
from typing import cast
from unittest.mock import AsyncMock

import pytest

from omnigent.entities.environment_filesystem import FilesystemPathNotFound
from omnigent.host import connect
from omnigent.inner.os_env import OSEnvironment
from omnigent.inner.sandbox import SandboxPolicy
from omnigent.runner import environment_filesystem
from omnigent.runner.environment_filesystem import CallerProcessFilesystem

pytestmark = pytest.mark.skipif(
    not environment_filesystem._BENEATH_SUPPORTED, reason="requires directory-relative opens"
)

_SANDBOX_BACKENDS = ["linux_bwrap", "darwin_seatbelt"]


def _helper_reply(target: Path) -> dict[str, object]:
    st = target.stat()
    return {
        "s": st.st_size,
        "m": 0,
        "d": False,
        "l": False,
        "r": True,
        "dev": st.st_dev,
        "ino": st.st_ino,
    }


def _download(fs: CallerProcessFilesystem, path: str) -> bytes:
    handle, _resolved, _size = asyncio.run(fs.open_download(path))
    with handle:
        return handle.read()


@pytest.fixture
def masked_workspace(tmp_path: Path) -> Path:
    workspace = (tmp_path / "workspace").resolve()
    (workspace / "lib").mkdir(parents=True)
    (workspace / "lib" / "notes.txt").write_bytes(b"workspace notes")
    (workspace / "lib" / ".env").write_bytes(b"nested secret")
    (workspace / ".env").write_bytes(b"top-level secret")
    (workspace / ".venv").mkdir()
    (workspace / ".venv" / "pyvenv.cfg").write_bytes(b"home = /usr")
    (workspace / "private").mkdir()
    (workspace / "private" / "key.pem").write_bytes(b"masked secret")
    return workspace


def _sandboxed_filesystem(
    workspace: Path,
    backend: str,
    reply_for: Path,
    *,
    recursive: bool = False,
    cwd_allow_hidden: list[str] | None = None,
    credential_source_paths: list[Path] | None = None,
    read_roots: list[Path] | None = None,
    extra_write_roots: list[Path] | None = None,
    skip_roots: list[Path] | None = None,
) -> CallerProcessFilesystem:
    # Mirrors what the backends' resolve() produces: the default `.venv`
    # allowance and a mask resolved to an absolute path.
    policy = SandboxPolicy(
        backend_type=backend,
        active=True,
        read_roots=read_roots,
        write_roots=[workspace, *(extra_write_roots or [])],
        write_files=[],
        allow_network=False,
        cwd_allow_hidden=[".venv"] if cwd_allow_hidden is None else cwd_allow_hidden,
        cwd_hidden_scan_recursive=recursive,
        mask_paths=[workspace / "private"],
        credential_source_paths=credential_source_paths,
        mask_scan_skip_roots=skip_roots,
    )
    fs = CallerProcessFilesystem(
        cast(OSEnvironment, SimpleNamespace(cwd=str(workspace), sandbox=policy))
    )
    # The forged reply claims a readable regular file on the very inode the
    # runner opened, so only the runner's own policy check can refuse.
    fs._helper_stat = AsyncMock(side_effect=lambda *_args, **_kwargs: _helper_reply(reply_for))
    return fs


@pytest.mark.parametrize("backend", _SANDBOX_BACKENDS)
def test_download_refuses_a_masked_path_despite_a_forged_reply(
    masked_workspace: Path, backend: str
) -> None:
    fs = _sandboxed_filesystem(masked_workspace, backend, masked_workspace / "private" / "key.pem")
    with pytest.raises(FilesystemPathNotFound):
        _download(fs, "private/key.pem")


@pytest.mark.parametrize("backend", _SANDBOX_BACKENDS)
def test_download_refuses_a_top_level_dotfile_despite_a_forged_reply(
    masked_workspace: Path, backend: str
) -> None:
    fs = _sandboxed_filesystem(masked_workspace, backend, masked_workspace / ".env")
    with pytest.raises(FilesystemPathNotFound):
        _download(fs, ".env")


@pytest.mark.parametrize("backend", _SANDBOX_BACKENDS)
def test_download_refuses_a_dotfile_reached_through_an_in_workspace_symlink(
    masked_workspace: Path, backend: str
) -> None:
    (masked_workspace / "env-link").symlink_to(".env")
    fs = _sandboxed_filesystem(masked_workspace, backend, masked_workspace / ".env")
    with pytest.raises(FilesystemPathNotFound):
        _download(fs, "env-link")


@pytest.mark.parametrize("backend", _SANDBOX_BACKENDS)
def test_download_of_a_nested_dotfile_follows_the_scan_depth(
    masked_workspace: Path, backend: str
) -> None:
    target = masked_workspace / "lib" / ".env"
    # A top-level-only scan leaves nested dotfiles visible to the sandbox.
    fs = _sandboxed_filesystem(masked_workspace, backend, target)
    assert _download(fs, "lib/.env") == b"nested secret"
    fs = _sandboxed_filesystem(masked_workspace, backend, target, recursive=True)
    with pytest.raises(FilesystemPathNotFound):
        _download(fs, "lib/.env")


@pytest.mark.parametrize("backend", _SANDBOX_BACKENDS)
def test_sandboxed_download_reads_an_ordinary_file(masked_workspace: Path, backend: str) -> None:
    fs = _sandboxed_filesystem(masked_workspace, backend, masked_workspace / "lib" / "notes.txt")
    assert _download(fs, "lib/notes.txt") == b"workspace notes"


@pytest.mark.parametrize("backend", _SANDBOX_BACKENDS)
def test_sandboxed_download_reads_an_allowed_hidden_entry(
    masked_workspace: Path, backend: str
) -> None:
    fs = _sandboxed_filesystem(
        masked_workspace, backend, masked_workspace / ".venv" / "pyvenv.cfg"
    )
    assert _download(fs, ".venv/pyvenv.cfg") == b"home = /usr"


@pytest.mark.parametrize("backend", _SANDBOX_BACKENDS)
def test_unset_allow_hidden_uses_the_backend_default(masked_workspace: Path, backend: str) -> None:
    fs = _sandboxed_filesystem(
        masked_workspace, backend, masked_workspace / ".venv" / "pyvenv.cfg"
    )
    fs._os_env.sandbox.cwd_allow_hidden = None
    assert _download(fs, ".venv/pyvenv.cfg") == b"home = /usr"
    with pytest.raises(FilesystemPathNotFound):
        _download(fs, ".env")


@pytest.mark.parametrize("backend", _SANDBOX_BACKENDS)
def test_allow_all_hidden_admits_a_top_level_dotfile(masked_workspace: Path, backend: str) -> None:
    fs = _sandboxed_filesystem(
        masked_workspace, backend, masked_workspace / ".env", cwd_allow_hidden=["*"]
    )
    assert _download(fs, ".env") == b"top-level secret"


@pytest.fixture
def granted_dir(tmp_path: Path) -> Path:
    granted = (tmp_path / "granted").resolve()
    (granted / "sub").mkdir(parents=True)
    (granted / "data.txt").write_bytes(b"granted data")
    (granted / ".env").write_bytes(b"granted secret")
    (granted / "sub" / ".env").write_bytes(b"nested granted secret")
    (granted / ".venv").mkdir()
    (granted / ".venv" / "pyvenv.cfg").write_bytes(b"home = /opt")
    return granted


def _granted_filesystem(
    workspace: Path,
    granted: Path,
    backend: str,
    grant: str,
    reply_for: Path,
    *,
    recursive: bool = False,
    cwd_allow_hidden: list[str] | None = None,
) -> CallerProcessFilesystem:
    return _sandboxed_filesystem(
        workspace,
        backend,
        reply_for,
        recursive=recursive,
        cwd_allow_hidden=cwd_allow_hidden,
        read_roots=[granted] if grant == "read" else None,
        extra_write_roots=[granted] if grant == "write" else None,
    )


_GRANTS = ["read", "write"]


@pytest.mark.parametrize("grant", _GRANTS)
@pytest.mark.parametrize("backend", _SANDBOX_BACKENDS)
def test_download_refuses_a_dotfile_under_a_granted_root(
    masked_workspace: Path, granted_dir: Path, backend: str, grant: str
) -> None:
    target = granted_dir / ".env"
    fs = _granted_filesystem(masked_workspace, granted_dir, backend, grant, target)
    with pytest.raises(FilesystemPathNotFound):
        _download(fs, str(target))
    fs._helper_stat.assert_not_awaited()


@pytest.mark.parametrize("grant", _GRANTS)
@pytest.mark.parametrize("backend", _SANDBOX_BACKENDS)
def test_download_reads_an_ordinary_file_under_a_granted_root(
    masked_workspace: Path, granted_dir: Path, backend: str, grant: str
) -> None:
    target = granted_dir / "data.txt"
    fs = _granted_filesystem(masked_workspace, granted_dir, backend, grant, target)
    assert _download(fs, str(target)) == b"granted data"


@pytest.mark.parametrize("grant", _GRANTS)
@pytest.mark.parametrize("backend", _SANDBOX_BACKENDS)
def test_download_reads_an_allowed_hidden_entry_under_a_granted_root(
    masked_workspace: Path, granted_dir: Path, backend: str, grant: str
) -> None:
    target = granted_dir / ".venv" / "pyvenv.cfg"
    fs = _granted_filesystem(masked_workspace, granted_dir, backend, grant, target)
    assert _download(fs, str(target)) == b"home = /opt"
    fs = _granted_filesystem(
        masked_workspace, granted_dir, backend, grant, granted_dir / ".env", cwd_allow_hidden=["*"]
    )
    assert _download(fs, str(granted_dir / ".env")) == b"granted secret"


@pytest.mark.parametrize("grant", _GRANTS)
@pytest.mark.parametrize("backend", _SANDBOX_BACKENDS)
def test_download_under_a_granted_root_follows_the_scan_depth(
    masked_workspace: Path, granted_dir: Path, backend: str, grant: str
) -> None:
    target = granted_dir / "sub" / ".env"
    fs = _granted_filesystem(masked_workspace, granted_dir, backend, grant, target)
    assert _download(fs, str(target)) == b"nested granted secret"
    fs = _granted_filesystem(masked_workspace, granted_dir, backend, grant, target, recursive=True)
    with pytest.raises(FilesystemPathNotFound):
        _download(fs, str(target))


@pytest.mark.parametrize("backend", _SANDBOX_BACKENDS)
def test_download_refuses_a_dotfile_under_a_nested_grant(
    masked_workspace: Path, granted_dir: Path, backend: str
) -> None:
    # A top-level-only scan walks each grant separately, so a nested grant's
    # own dotfiles stay masked.
    target = granted_dir / "sub" / ".env"
    fs = _sandboxed_filesystem(
        masked_workspace,
        backend,
        target,
        read_roots=[granted_dir],
        extra_write_roots=[granted_dir / "sub"],
    )
    with pytest.raises(FilesystemPathNotFound):
        _download(fs, str(target))


@pytest.mark.parametrize("backend", _SANDBOX_BACKENDS)
def test_download_reads_a_dotfile_under_a_skipped_scan_root(
    masked_workspace: Path, granted_dir: Path, backend: str
) -> None:
    target = granted_dir / ".env"
    fs = _sandboxed_filesystem(
        masked_workspace,
        backend,
        target,
        extra_write_roots=[granted_dir],
        skip_roots=[granted_dir],
    )
    assert _download(fs, str(target)) == b"granted secret"


@pytest.mark.parametrize("backend", _SANDBOX_BACKENDS)
def test_download_refuses_a_dotfile_created_after_the_helper_launched(
    masked_workspace: Path, backend: str
) -> None:
    # The policy does not record when the helper launched, so a top-level
    # dotfile created later is refused even though the sandbox's own view
    # still shows it, until the helper relaunches.
    fs = _sandboxed_filesystem(masked_workspace, backend, masked_workspace / ".gitignore")
    (masked_workspace / ".gitignore").write_bytes(b"*.pyc")
    with pytest.raises(FilesystemPathNotFound):
        _download(fs, ".gitignore")


def _on_disk_spelling(path: Path) -> Path:
    """Return the existing entry that *path* names with case ignored, else *path*.

    The test filesystem is usually case-sensitive, so a case variant of a
    masked name does not exist there. Case-insensitive APFS opens the masked
    entry's inode for such a variant; matching each component ignoring case
    stands in for that volume.
    """
    if path.exists():
        return path
    current = Path(path.anchor)
    for part in path.relative_to(path.anchor).parts:
        if not current.is_dir():
            return path
        match = next(
            (entry for entry in current.iterdir() if entry.name.lower() == part.lower()), None
        )
        if match is None:
            return path
        current = match
    return current


def _case_insensitive_filesystem(
    fs: CallerProcessFilesystem, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Both the mask identity and the download open must fold case the way APFS
    # does, or the variant would never reach the masked inode in the first place.
    inode_identity = environment_filesystem._inode_identity
    monkeypatch.setattr(
        environment_filesystem,
        "_inode_identity",
        lambda path: inode_identity(_on_disk_spelling(path)),
    )
    open_download_fd = fs._open_download_fd
    monkeypatch.setattr(
        fs, "_open_download_fd", lambda resolved: open_download_fd(_on_disk_spelling(resolved))
    )


@pytest.mark.parametrize("backend", _SANDBOX_BACKENDS)
def test_download_refuses_a_case_variant_of_a_masked_path(
    masked_workspace: Path, backend: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The spelling check alone misses `Private`; only the inode of the masked
    # directory catches it, and the forged reply still claims the same file.
    fs = _sandboxed_filesystem(masked_workspace, backend, masked_workspace / "private" / "key.pem")
    _case_insensitive_filesystem(fs, monkeypatch)
    with pytest.raises(FilesystemPathNotFound):
        _download(fs, "Private/key.pem")


@pytest.mark.parametrize("backend", _SANDBOX_BACKENDS)
def test_download_refuses_a_case_variant_of_an_allowed_hidden_name(
    masked_workspace: Path, backend: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    # `.Venv` on disk is not the allowed `.venv`, so the sandbox scan masks it,
    # but a request spelled `.venv` opens it on a case-insensitive volume, where
    # the two names can't both exist.
    shutil.rmtree(masked_workspace / ".venv")
    (masked_workspace / ".Venv").mkdir()
    (masked_workspace / ".Venv" / "secret.txt").write_bytes(b"masked dot entry")
    fs = _sandboxed_filesystem(
        masked_workspace, backend, masked_workspace / ".Venv" / "secret.txt"
    )
    _case_insensitive_filesystem(fs, monkeypatch)
    with pytest.raises(FilesystemPathNotFound):
        _download(fs, ".venv/secret.txt")


@pytest.mark.parametrize("backend", _SANDBOX_BACKENDS)
def test_sandboxed_download_reads_a_case_variant_of_an_unmasked_path(
    masked_workspace: Path, backend: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    fs = _sandboxed_filesystem(masked_workspace, backend, masked_workspace / "lib" / "notes.txt")
    _case_insensitive_filesystem(fs, monkeypatch)
    assert _download(fs, "LIB/notes.txt") == b"workspace notes"


def _case_variant(path: Path) -> Path:
    return path.with_name(path.name.upper())


@pytest.mark.parametrize("backend", _SANDBOX_BACKENDS)
def test_download_refuses_a_dotfile_under_a_case_variant_of_the_workspace(
    masked_workspace: Path, backend: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    # An ancestor read grant admits the case-varied spelling, whose scan
    # reaches only the non-hidden workspace name; the workspace scan must
    # still recognize its root.
    target = masked_workspace / ".env"
    fs = _sandboxed_filesystem(
        masked_workspace, backend, target, read_roots=[masked_workspace.parent]
    )
    _case_insensitive_filesystem(fs, monkeypatch)
    with pytest.raises(FilesystemPathNotFound):
        _download(fs, str(_case_variant(masked_workspace) / ".env"))
    fs._helper_stat.assert_not_awaited()


@pytest.mark.parametrize("backend", _SANDBOX_BACKENDS)
def test_download_refuses_a_dotfile_under_a_case_variant_of_a_nested_grant(
    masked_workspace: Path, granted_dir: Path, backend: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The outer grant's top-level scan sees only `SUB`; the nested grant's
    # scan masks `.env` and must recognize its root under the other spelling.
    target = granted_dir / "sub" / ".env"
    fs = _sandboxed_filesystem(
        masked_workspace,
        backend,
        target,
        read_roots=[granted_dir],
        extra_write_roots=[granted_dir / "sub"],
    )
    _case_insensitive_filesystem(fs, monkeypatch)
    with pytest.raises(FilesystemPathNotFound):
        _download(fs, str(granted_dir / "SUB" / ".env"))
    fs._helper_stat.assert_not_awaited()


@pytest.mark.parametrize("backend", _SANDBOX_BACKENDS)
def test_download_reads_an_ordinary_file_under_a_case_variant_of_the_workspace(
    masked_workspace: Path, backend: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = masked_workspace / "lib" / "notes.txt"
    fs = _sandboxed_filesystem(
        masked_workspace, backend, target, read_roots=[masked_workspace.parent]
    )
    _case_insensitive_filesystem(fs, monkeypatch)
    variant = _case_variant(masked_workspace) / "lib" / "notes.txt"
    assert _download(fs, str(variant)) == b"workspace notes"


def test_mask_check_switch_restores_the_previous_check(
    masked_workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OMNIGENT_DOWNLOAD_MASK_CHECK", "0")
    fs = _sandboxed_filesystem(masked_workspace, "linux_bwrap", masked_workspace / ".env")
    # The switch is an escape hatch only: with it, the forged reply is trusted again.
    assert _download(fs, ".env") == b"top-level secret"


def test_mask_check_skips_backends_that_do_not_mask(masked_workspace: Path) -> None:
    fs = _sandboxed_filesystem(masked_workspace, "windows_jobobject", masked_workspace / ".env")
    assert _download(fs, ".env") == b"top-level secret"


@pytest.mark.parametrize("backend", _SANDBOX_BACKENDS)
def test_download_refuses_a_credential_source_despite_a_forged_reply(
    masked_workspace: Path, backend: str
) -> None:
    creds = masked_workspace / "creds"
    creds.mkdir()
    (creds / "token.json").write_bytes(b"credential")
    fs = _sandboxed_filesystem(
        masked_workspace, backend, creds / "token.json", credential_source_paths=[creds]
    )
    with pytest.raises(FilesystemPathNotFound):
        _download(fs, "creds/token.json")


def test_download_refuses_a_seatbelt_home_library_file_despite_a_forged_reply(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # With the root at $HOME, Seatbelt's default `$HOME/Library` denial applies
    # to the relative path a helper would otherwise be asked about.
    home = (tmp_path / "home").resolve()
    (home / "Library" / "Cookies").mkdir(parents=True)
    cookies = home / "Library" / "Cookies" / "cookies.db"
    cookies.write_bytes(b"browser cookies")
    monkeypatch.setenv("HOME", str(home))
    fs = _sandboxed_filesystem(home, "darwin_seatbelt", cookies)
    with pytest.raises(FilesystemPathNotFound):
        _download(fs, "Library/Cookies/cookies.db")


def test_home_library_denial_is_not_applied_to_linux_bwrap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = (tmp_path / "home").resolve()
    (home / "Library").mkdir(parents=True)
    cookies = home / "Library" / "cookies.db"
    cookies.write_bytes(b"browser cookies")
    monkeypatch.setenv("HOME", str(home))
    fs = _sandboxed_filesystem(home, "linux_bwrap", cookies)
    assert _download(fs, "Library/cookies.db") == b"browser cookies"


@pytest.mark.parametrize(
    ("name", "value"),
    [("OMNIGENT_DOWNLOAD_MASK_CHECK", "0"), ("OMNIGENT_DOWNLOAD_PATH_OPEN", "1")],
)
def test_download_switches_reach_the_runner_env(
    monkeypatch: pytest.MonkeyPatch, name: str, value: str
) -> None:
    # The host filters its environment through _build_runner_env; a switch
    # must survive that hop, or setting it on the host does nothing.
    monkeypatch.setenv(name, value)
    runner_env = connect._build_runner_env(
        dict(os.environ),
        server_url="https://example.test",
        runner_id="runner_test",
        binding_token="synthetic-binding-token",
        workspace="/tmp/workspace",
        parent_pid=12345,
    )
    assert runner_env[name] == value
