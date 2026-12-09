"""Safe extraction for the Databricks Apps web UI archive."""

from __future__ import annotations

import shutil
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


def find_web_ui_archive_parts(directory: Path) -> list[Path]:
    """Return the archive's numbered parts in order, else the unsplit archive."""
    parts = sorted(directory.glob(f"{ARCHIVE_NAME}.part-*"))
    if parts:
        return parts
    archive = directory / ARCHIVE_NAME
    return [archive] if archive.is_file() else []


def extract_web_ui_archive(parts: Sequence[Path], destination: Path) -> None:
    """Join the archive ``parts`` and safely extract them into ``destination``."""
    with tempfile.TemporaryFile() as joined:
        for part in parts:
            with part.open("rb") as handle:
                shutil.copyfileobj(handle, joined)
        joined.seek(0)
        try:
            _extract_bounded(joined, destination)
        except (EOFError, zlib.error) as exc:
            # A missing or damaged part corrupts the gzip stream.
            raise ValueError(f"archive is incomplete or corrupt: {exc}") from exc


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
