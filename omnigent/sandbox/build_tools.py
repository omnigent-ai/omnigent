"""Verify pinned runner tools and publish protected cache generations."""

from __future__ import annotations

import hashlib
import json
import os
import stat
import tarfile
import tempfile
import time
from collections.abc import Sequence
from contextlib import AbstractContextManager, suppress
from dataclasses import asdict, dataclass
from pathlib import Path, PurePosixPath
from typing import Protocol


class CacheError(ValueError):
    """A release or cache entry cannot be trusted."""


class ReleaseBody(Protocol):
    def read(self, size: int = -1, /) -> bytes: ...


class ReleaseSource(Protocol):
    def open(self, url: str, *, deadline: float) -> AbstractContextManager[ReleaseBody]: ...


@dataclass(frozen=True)
class ToolFile:
    name: str
    member: str | None
    size: int
    sha256: str


@dataclass(frozen=True)
class ToolRelease:
    version: str
    url: str
    size: int
    sha256: str
    files: tuple[ToolFile, ...]


# Only these five executables are selected from the upstream distributions.
# Versions and archive/member digests are reviewed runner data, never workspace input.
PINNED_RELEASES = (
    ToolRelease(
        "buildkit-v0.35.1-runc-v1.5.2",
        "https://github.com/moby/buildkit/releases/download/v0.35.1/buildkit-v0.35.1.linux-amd64.tar.gz",
        94617646,
        "b248c2b91698aafef11818fe8b681dc5e341581f7d5676709ff45ca1f29b0408",
        (
            ToolFile(
                "buildkitd",
                "bin/buildkitd",
                81658881,
                "56fc35278d0a32f20eec7d11c6413775e2786ae9cef22c9dfdbac85e8383cb4d",
            ),
            ToolFile(
                "buildkit-runc",
                "bin/buildkit-runc",
                14207336,
                "bffb2e04341a44eb99167b764881007ff0dd7eb976c502feeaa2b98f56fe21b0",
            ),
        ),
    ),
    ToolRelease(
        "rootlesskit-v3.4.0",
        "https://github.com/rootless-containers/rootlesskit/releases/download/v3.4.0/rootlesskit-x86_64.tar.gz",
        24121367,
        "1a0a0f65c557f0a4af408e2843b9d6ffbef7a14b31b97e8a0d1c42a8339a736a",
        (
            ToolFile(
                "rootlesskit",
                "rootlesskit",
                24330503,
                "3849be7c555c084cdfa9c6b6f22d01c7765504d18ba4629115f1444af35a42bf",
            ),
        ),
    ),
    ToolRelease(
        "docker-cli-v29.10.1",
        "https://download.docker.com/linux/static/stable/x86_64/docker-29.10.1.tgz",
        78759647,
        "061642059fa7f2ed9b2f04a327a951cff4249585cf04b2661c2a6539197c9962",
        (
            ToolFile(
                "docker",
                "docker/docker",
                34627549,
                "f71558dcbb6c2e028fc5c7cf67270ef6fafd9cc865570b73700d405b2c2ebc02",
            ),
        ),
    ),
    ToolRelease(
        "buildx-v0.39.1",
        "https://github.com/docker/buildx/releases/download/v0.39.1/buildx-v0.39.1.linux-amd64",
        68296864,
        "903090816da68f8bc1a2ff5346dd163a5adacfce4548d003c75df42cd47a9bf4",
        (
            ToolFile(
                "docker-buildx",
                None,
                68296864,
                "903090816da68f8bc1a2ff5346dd163a5adacfce4548d003c75df42cd47a9bf4",
            ),
        ),
    ),
)


def _directory(path: Path) -> int:
    return os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)


def _cache_root(root: Path, write_paths: Sequence[Path]) -> int:
    if not root.is_absolute() or ".." in root.parts or root == Path("/"):
        raise CacheError("Build-tool cache requires an absolute private directory")
    for grant in write_paths:
        grant = grant.resolve()
        if root == grant or root in grant.parents or grant in root.parents:
            raise CacheError("Build-tool cache overlaps an agent write grant")
    fd = _directory(Path("/"))
    # In an outer user namespace the filesystem root owner may be unmapped.
    root_owner = os.fstat(fd).st_uid
    try:
        for index, part in enumerate(root.parts[1:]):
            last = index == len(root.parts) - 2
            if last:
                with suppress(FileExistsError):
                    os.mkdir(part, 0o700, dir_fd=fd)
            next_fd = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            os.close(fd)
            fd = next_fd
            info = os.fstat(fd)
            sticky_root = info.st_uid == root_owner and bool(info.st_mode & stat.S_ISVTX)
            if info.st_uid not in {root_owner, os.getuid()} or (
                info.st_mode & 0o022 and not sticky_root
            ):
                raise CacheError("Unsafe build-tool cache ancestor")
            if last and (info.st_uid != os.getuid() or info.st_mode & 0o077):
                raise CacheError("Build-tool cache must be runner-owned and private")
        return fd
    except BaseException:
        os.close(fd)
        raise


def _hash_file(fd: int, size: int) -> str:
    digest = hashlib.sha256()
    with os.fdopen(fd, "rb") as stream:
        remaining = size + 1
        while remaining:
            chunk = stream.read(min(1024 * 1024, remaining))
            if not chunk:
                break
            remaining -= len(chunk)
            digest.update(chunk)
    if remaining != 1:
        raise CacheError("Build-tool file has the wrong length")
    return digest.hexdigest()


def _valid(directory: Path, files: tuple[ToolFile, ...]) -> bool:
    try:
        fd = _directory(directory)
    except FileNotFoundError:
        return False
    try:
        info = os.fstat(fd)
        if info.st_uid != os.getuid() or info.st_mode & 0o022:
            raise CacheError("Unsafe build-tool generation directory")
        if info.st_mode & 0o222:
            return False
        with os.scandir(fd) as entries:
            names = {entry.name for _, entry in zip(range(len(files) + 1), entries, strict=False)}
        if names - {tool.name for tool in files}:
            raise CacheError("Unexpected build-tool cache contents")
        for tool in files:
            try:
                child = os.open(tool.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
            except FileNotFoundError:
                return False
            info = os.fstat(child)
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_uid != os.getuid()
                or info.st_nlink != 1
                or stat.S_IMODE(info.st_mode) != 0o500
            ):
                os.close(child)
                raise CacheError("Unsafe cached build-tool file")
            if info.st_size != tool.size or _hash_file(child, tool.size) != tool.sha256:
                if info.st_size != tool.size:
                    os.close(child)
                return False
        return True
    finally:
        os.close(fd)


def _write(stream: ReleaseBody, target: Path, size: int, sha256: str, deadline: float) -> None:
    digest = hashlib.sha256()
    total = 0
    with target.open("xb") as output:
        while True:
            if time.monotonic() > deadline:
                raise CacheError("Build-tool download deadline exceeded")
            chunk = stream.read(min(1024 * 1024, size - total + 1))
            if not chunk:
                break
            total += len(chunk)
            if total > size:
                raise CacheError("Build-tool download exceeds its pinned length")
            digest.update(chunk)
            output.write(chunk)
        if total != size or digest.hexdigest() != sha256:
            raise CacheError("Build-tool checksum or length mismatch")
        output.flush()
        os.fsync(output.fileno())


def _extract(archive: Path, release: ToolRelease, stage: Path, deadline: float) -> None:
    selected = {tool.member: tool for tool in release.files}
    seen: set[str] = set()
    expanded = 0
    with tarfile.open(archive, "r:gz") as tar:
        for member in tar:
            if time.monotonic() > deadline:
                raise CacheError("Build-tool extraction deadline exceeded")
            name = PurePosixPath(member.name)
            expanded += member.size
            if (
                name.is_absolute()
                or ".." in name.parts
                or member.name in seen
                or not (member.isfile() or member.isdir())
                or len(seen) >= 256
                or expanded > 1024 * 1024 * 1024
            ):
                raise CacheError("Unsafe build-tool archive")
            seen.add(member.name)
            if tool := selected.get(member.name):
                if not member.isfile() or member.size != tool.size:
                    raise CacheError("Invalid selected build-tool archive member")
                stream = tar.extractfile(member)
                assert stream is not None
                with stream:
                    _write(stream, stage / tool.name, tool.size, tool.sha256, deadline)
                (stage / tool.name).chmod(0o500)
    if not selected.keys() <= seen:
        raise CacheError("Build-tool archive is missing a selected member")


def _remove_flat(directory: Path, names: set[str]) -> None:
    fd = _directory(directory)
    try:
        os.fchmod(fd, 0o700)
        for name in names:
            with suppress(FileNotFoundError):
                os.unlink(name, dir_fd=fd)
    finally:
        os.close(fd)
    directory.rmdir()


_LOCK_WAIT_SECONDS = 5


def acquire_lock(descriptor: int) -> None:
    """Take an exclusive lock without waiting indefinitely for another preparation."""
    import fcntl

    deadline = time.monotonic() + _LOCK_WAIT_SECONDS
    while True:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return
        except BlockingIOError as error:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(
                    "Builder lock wait expired; leaving state for a later sweep"
                ) from error
            time.sleep(min(0.05, remaining))


def prepare_tool_cache(
    root: Path,
    source: ReleaseSource,
    *,
    write_paths: Sequence[Path],
    releases: tuple[ToolRelease, ...] = PINNED_RELEASES,
) -> Path:
    """Provision pinned releases into a verified, read-only cache generation.

    The caller supplies the protected cache root, complete agent write grants and
    an explicit filtered source. Production callers must use the pinned releases;
    the parameter also supports small release fixtures at the network boundary.
    """
    files = tuple(tool for release in releases for tool in release.files)
    names = {tool.name for tool in files}
    if (
        not files
        or len(names) != len(files)
        or any(
            name in {"", ".", "..", ".archive"}
            or "\x00" in name
            or PurePosixPath(name).name != name
            for name in names
        )
    ):
        raise CacheError("Invalid runner release manifest")
    key = hashlib.sha256(
        json.dumps([asdict(item) for item in releases], sort_keys=True).encode()
    ).hexdigest()
    root_fd = _cache_root(root, write_paths)
    lock_fd = -1
    stage: Path | None = None
    try:
        lock_fd = os.open(".lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600, dir_fd=root_fd)
        info = os.fstat(lock_fd)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.getuid()
            or info.st_nlink != 1
            or info.st_mode & 0o077
        ):
            raise CacheError("Unsafe build-tool cache lock")
        acquire_lock(lock_fd)
        target = root / key
        if _valid(target, files):
            return target
        if os.path.lexists(target):
            raise CacheError(
                "Build-tool generation failed verification; remove it before retrying"
            )
        stage = Path(tempfile.mkdtemp(prefix=".stage-", dir=root))
        deadline = time.monotonic() + 600
        for release in releases:
            archive = stage / ".archive"
            with source.open(release.url, deadline=deadline) as stream:
                _write(stream, archive, release.size, release.sha256, deadline)
            if len(release.files) == 1 and release.files[0].member is None:
                tool = release.files[0]
                with archive.open("rb") as stream:
                    _write(stream, stage / tool.name, tool.size, tool.sha256, deadline)
                (stage / tool.name).chmod(0o500)
            else:
                _extract(archive, release, stage, deadline)
            archive.unlink()
        stage.chmod(0o500)
        if not _valid(stage, files):
            raise CacheError("Incomplete build-tool generation")
        # The lock serializes publication; returned generations are never mutated.
        os.replace(stage, target)
        stage = None
        os.fsync(root_fd)
        return target
    finally:
        if stage is not None:
            _remove_flat(stage, names | {".archive"})
        if lock_fd >= 0:
            os.close(lock_fd)
        os.close(root_fd)
