"""Tests for file entity dataclass."""

from __future__ import annotations

from omnigent.entities.file import StoredFile


def test_stored_file_minimal() -> None:
    f = StoredFile(
        id="file_abc123",
        created_at=1700000000,
        filename="report.pdf",
        bytes=1024,
    )
    assert f.id == "file_abc123"
    assert f.filename == "report.pdf"
    assert f.bytes == 1024
    assert f.content_type is None
    assert f.session_id is None
