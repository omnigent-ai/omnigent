"""Unit tests for disk-full (ENOSPC/EDQUOT) native terminal start messages."""

from __future__ import annotations

import errno

import pytest

from omnigent.runner.native.orchestration import (
    _NATIVE_TERMINAL_START_FAILED_CODE,
    _native_terminal_start_error_payload,
)


@pytest.mark.parametrize(
    "err",
    [
        OSError(errno.ENOSPC, "No space left on device"),
        OSError(getattr(errno, "EDQUOT", errno.ENOSPC), "Disk quota exceeded"),
    ],
)
def test_disk_full_start_error_surfaces_actionable_message(err: OSError) -> None:
    """``ENOSPC`` / ``EDQUOT`` keeps the structured errno cause and appends disk-full guidance."""
    payload = _native_terminal_start_error_payload(err, "Codex", session_id="conv_disk")

    assert payload["code"] == _NATIVE_TERMINAL_START_FAILED_CODE
    assert "Native Codex terminal failed to start (OSError errno" in payload["message"]
    assert (
        "The host's disk is full; free disk space on the host and try again." in payload["message"]
    )
