"""Guard pinned cache integrity, safe publication and reuse across hostile filesystem inputs."""

from __future__ import annotations

import hashlib
import io
import os
import sys
import tarfile
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path

import pytest

from omnigent.sandbox.build_tools import CacheError, ToolFile, ToolRelease, prepare_tool_cache

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="Build-tool cache targets Linux")


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class Releases:
    """A release service boundary that can be offline or interrupt a response."""

    def __init__(self, data: dict[str, bytes], *, interrupted: bool = False) -> None:
        self.data = data
        self.interrupted = interrupted

    @contextmanager
    def open(self, url: str, *, deadline: float | None = None) -> Iterator[io.BytesIO]:
        if url not in self.data:
            raise OSError("Release service offline")

        class Interrupted(io.BytesIO):
            def read(self, size: int = -1, /) -> bytes:
                if self.tell():
                    raise OSError("Interrupted response")
                return super().read(min(size, 1))

        with (Interrupted if self.interrupted else io.BytesIO)(self.data[url]) as stream:
            yield stream


def _release(case: str) -> tuple[ToolRelease, bytes, bytes]:
    binary = b"verified release payload"
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        info = tarfile.TarInfo("bin/tool")
        info.size = len(binary)
        if case in {"symlink-member", "hardlink-member", "fifo-member"}:
            info.type = {
                "symlink-member": tarfile.SYMTYPE,
                "hardlink-member": tarfile.LNKTYPE,
                "fifo-member": tarfile.FIFOTYPE,
            }[case]
            info.linkname = "../../outside"
            info.size = 0
        archive.addfile(info, io.BytesIO(binary))
        if case == "traversal":
            traversal = tarfile.TarInfo("../../outside")
            traversal.size = len(binary)
            archive.addfile(traversal, io.BytesIO(b"!" * len(binary)))
        if case == "duplicate-member":
            archive.addfile(info, io.BytesIO(binary))
    payload = binary if case == "raw" else buffer.getvalue()
    tool = ToolFile("tool", None if case == "raw" else "bin/tool", len(binary), _sha(binary))
    if case == "member-hash":
        tool = replace(tool, sha256="0" * 64)
    if case == "missing-member":
        tool = replace(tool, member="bin/missing")
    release = ToolRelease(
        "v1", "https://releases.example.test/tool", len(payload), _sha(payload), (tool,)
    )
    if case == "archive-hash":
        release = replace(release, sha256="0" * 64)
    if case == "overlong":
        release = replace(release, size=len(payload) - 1)
    return release, payload, binary


# A single boundary grid catches cache poisoning and partial multi-file publication.
@pytest.mark.parametrize(
    "case",
    [
        "raw",
        "offline-hit",
        "corrupt",
        "directory-writable",
        "new-pin",
        "interrupted",
        "second-release",
        "archive-hash",
        "member-hash",
        "missing-member",
        "overlong",
        "traversal",
        "symlink-member",
        "hardlink-member",
        "fifo-member",
        "duplicate-member",
        "write-grant",
        "grant-inside-cache",
        "root-symlink",
        "ancestor-symlink",
        "writable-ancestor",
        "public-root",
        "lock-symlink",
        "lock-hardlink",
        "file-symlink",
        "file-hardlink",
        "file-mode",
        "file-not-executable",
        "extra-file",
        "concurrent",
    ],
)
def test_release_cache_boundary(case: str, tmp_path: Path) -> None:
    root = tmp_path / "cache"
    release, payload, binary = _release(case)
    source = Releases({release.url: payload}, interrupted=case == "interrupted")
    releases = (release,)
    grants: list[Path] = []
    sentinel = tmp_path / "outside"
    sentinel.write_bytes(binary)
    sentinel.chmod(0o600 if case == "lock-hardlink" else 0o500)
    sentinel_info = sentinel.stat()
    if case == "write-grant":
        grants = [tmp_path]
    if case == "grant-inside-cache":
        grants = [root / "nested"]
    if case in {"root-symlink", "ancestor-symlink"}:
        real = tmp_path / "real"
        real.mkdir(mode=0o700)
        root.symlink_to(real, target_is_directory=True)
        if case == "ancestor-symlink":
            root /= "child"
    if case == "writable-ancestor":
        root.mkdir(mode=0o777)
        root.chmod(0o777)
        root /= "child"
    if case in {"public-root", "lock-symlink", "lock-hardlink"}:
        root.mkdir(mode=0o700)
        if case == "public-root":
            root.chmod(0o755)
        elif case == "lock-symlink":
            (root / ".lock").symlink_to(sentinel)
        else:
            os.link(sentinel, root / ".lock")
    if case in {"second-release", "corrupt"}:
        extra = ToolFile("second", None, len(binary), _sha(binary))
        releases += (
            ToolRelease("v1", release.url + "-second", len(binary), _sha(binary), (extra,)),
        )
        if case == "corrupt":
            source.data[releases[-1].url] = binary

    failures = {
        "interrupted",
        "second-release",
        "archive-hash",
        "member-hash",
        "missing-member",
        "overlong",
        "traversal",
        "symlink-member",
        "hardlink-member",
        "fifo-member",
        "duplicate-member",
        "write-grant",
        "grant-inside-cache",
        "root-symlink",
        "ancestor-symlink",
        "writable-ancestor",
        "public-root",
        "lock-symlink",
        "lock-hardlink",
    }
    if case in failures:
        with pytest.raises((CacheError, OSError)):
            prepare_tool_cache(root, source, write_paths=grants, releases=releases)
        assert sentinel.read_bytes() == binary
        assert sentinel.stat().st_ino == sentinel_info.st_ino
        assert sentinel.stat().st_mode == sentinel_info.st_mode
        if root.is_dir() and not root.is_symlink():
            assert not any(p.name.startswith(".stage-") for p in root.iterdir())
        if case == "second-release":
            assert {p.name for p in root.iterdir()} == {".lock"}
        return

    def prepare() -> Path:
        return prepare_tool_cache(root, source, write_paths=[], releases=releases)

    if case == "concurrent":
        with ThreadPoolExecutor(max_workers=2) as pool:
            first, second = list(pool.map(lambda _: prepare(), range(2)))
        assert first == second
    else:
        first = prepare()
    assert (first / "tool").read_bytes() == binary
    assert (first / "tool").stat().st_mode & 0o7777 == 0o500
    if case == "offline-hit":
        assert prepare_tool_cache(root, Releases({}), write_paths=[], releases=releases) == first
    if case == "new-pin":
        new = (replace(release, version="v2"),)
        with pytest.raises(OSError):
            prepare_tool_cache(root, Releases({}), write_paths=[], releases=new)
        assert prepare_tool_cache(root, source, write_paths=[], releases=new) != first
    if case in {"corrupt", "directory-writable"}:
        if case == "corrupt":
            (first / "tool").chmod(0o600)
            (first / "tool").write_bytes(b"!" * len(binary))
            (first / "tool").chmod(0o500)
        else:
            first.chmod(0o700)
        source.data.clear()
        # Retained readers must never observe an in-place repair of their generation.
        before = {
            p.name: (p.stat().st_ino, p.stat().st_mode, p.read_bytes()) for p in first.iterdir()
        }
        directory = first.stat()
        with pytest.raises(CacheError, match="failed verification"):
            prepare()
        assert first.stat().st_ino == directory.st_ino
        assert first.stat().st_mode == directory.st_mode
        assert {
            p.name: (p.stat().st_ino, p.stat().st_mode, p.read_bytes()) for p in first.iterdir()
        } == before
        if case == "corrupt":
            assert (first / "second").read_bytes() == binary
    if case.startswith("file-") or case == "extra-file":
        first.chmod(0o700)
        if case == "extra-file":
            (first / "unexpected").write_bytes(b"not pinned")
        elif case == "file-mode":
            (first / "tool").chmod(0o700)
        elif case == "file-not-executable":
            (first / "tool").chmod(0o400)
        else:
            (first / "tool").unlink()
            if case == "file-symlink":
                (first / "tool").symlink_to(sentinel)
            else:
                os.link(sentinel, first / "tool")
        first.chmod(0o500)
        with pytest.raises((CacheError, OSError)):
            prepare()
        assert sentinel.read_bytes() == binary
        assert sentinel.stat().st_ino == sentinel_info.st_ino
        assert sentinel.stat().st_mode == sentinel_info.st_mode
    assert not any(p.name.startswith(".stage-") for p in root.iterdir())
