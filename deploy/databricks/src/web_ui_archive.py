"""Safe extraction for the Databricks Apps web UI archive."""

from __future__ import annotations

import gzip
import tarfile
import tempfile
import zlib
from collections.abc import Sequence
from pathlib import Path
from typing import IO

ARCHIVE_NAME = "web-ui.tar.gz"

# These bounds apply after gzip expansion. deploy.py splits the compressed
# archive into parts under Databricks Apps' 10 MiB source-file limit.
MAX_MEMBERS = 4096
MAX_MEMBER_BYTES = 10 * 1024 * 1024
MAX_EXTRACTED_BYTES = 100 * 1024 * 1024
# The tar stream adds a 512-byte header plus up to 511 bytes of padding per
# member, and end-of-archive blocks, on top of the members' own bytes.
_MAX_TAR_STREAM_BYTES = MAX_EXTRACTED_BYTES + MAX_MEMBERS * 1024 + 64 * 1024
# The joined compressed parts are copied to a temporary file before they are
# checked; bound that copy too (gzip accepts trailing zero padding for free).
MAX_ARCHIVE_PARTS = 64
MAX_COMPRESSED_BYTES = MAX_EXTRACTED_BYTES
_PART_PREFIX = f"{ARCHIVE_NAME}.part-"


def find_web_ui_archive_parts(directory: Path) -> list[Path]:
    """Return the archive's numbered parts in order, else the unsplit archive."""
    parts = sorted(directory.glob(f"{ARCHIVE_NAME}.part-*"))
    if parts:
        return parts
    archive = directory / ARCHIVE_NAME
    return [archive] if archive.is_file() else []


def extract_web_ui_archive(parts: Sequence[Path], destination: Path) -> None:
    """Join the archive ``parts`` and safely extract them into ``destination``.

    :raises ValueError: If a part is missing, out of order or damaged, before
        anything is written to ``destination``.
    """
    _check_parts_are_contiguous(parts)
    if len(parts) > MAX_ARCHIVE_PARTS:
        raise ValueError(f"archive has too many parts ({len(parts)})")
    with tempfile.TemporaryFile() as joined:
        copied = 0
        for part in parts:
            with part.open("rb") as handle:
                while chunk := handle.read(1024 * 1024):
                    copied += len(chunk)
                    if copied > MAX_COMPRESSED_BYTES:
                        raise ValueError("archive parts exceed the compressed size limit")
                    joined.write(chunk)
        joined.seek(0)
        try:
            # tarfile can stop at a damaged header without reading the gzip
            # trailer, so check the whole stream's length and CRC first.
            _check_gzip_stream(joined)
            joined.seek(0)
            _extract_bounded(joined, destination)
        except (EOFError, zlib.error, gzip.BadGzipFile) as exc:
            # A missing or damaged part corrupts the gzip stream.
            raise ValueError(f"archive is incomplete or corrupt: {exc}") from exc


def _check_parts_are_contiguous(parts: Sequence[Path]) -> None:
    """Refuse numbered parts unless they run ``part-000`` to ``part-N`` without a gap."""
    names = [part.name for part in parts]
    if not any(name.startswith(_PART_PREFIX) for name in names):
        return
    expected = [f"{_PART_PREFIX}{index:03d}" for index in range(len(names))]
    if names != expected:
        raise ValueError(f"archive parts are missing or out of order: {names}")


def _check_gzip_stream(archive: IO[bytes]) -> None:
    """Read the whole gzip stream, bounded, so a truncated or corrupt one raises."""
    total = 0
    with gzip.GzipFile(fileobj=archive, mode="rb") as stream:
        while chunk := stream.read(1024 * 1024):
            total += len(chunk)
            if total > _MAX_TAR_STREAM_BYTES:
                raise ValueError("archive expands beyond the web UI size limit")


def _extract_bounded(archive: IO[bytes], destination: Path) -> None:
    with tarfile.open(fileobj=archive, mode="r:gz") as tar:
        members = []
        total_size = 0
        # Iterate headers and validate each one before advancing over its data.
        # This rejects a single large member before reading its compressed body.
        for member in tar:
            members.append(member)
            if len(members) > MAX_MEMBERS:
                raise ValueError(f"archive has too many members ({len(members)})")
            if member.isfile():
                if member.size < 0 or member.size > MAX_MEMBER_BYTES:
                    raise ValueError("archive contains a file over the 10 MB limit")
                total_size += member.size
                if total_size > MAX_EXTRACTED_BYTES:
                    raise ValueError("archive expands beyond the web UI size limit")
        # The data filter rejects absolute paths, traversal, links, and special
        # files that could escape or mutate state outside the extraction root.
        tar.extractall(destination, members=members, filter="data")
