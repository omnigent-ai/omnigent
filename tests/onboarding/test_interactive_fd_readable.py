"""Tests for the fd-readiness probe used by the interactive picker."""

from __future__ import annotations

import os
import resource
import select

import pytest

from omnigent.onboarding.interactive import _fd_readable


@pytest.mark.skipif(not hasattr(select, "poll"), reason="poll is POSIX-only")
def test_fd_readable_handles_descriptors_above_fd_setsize():
    """A terminal descriptor at or above FD_SETSIZE must not raise."""
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    if hard < 1100:
        pytest.skip("RLIMIT_NOFILE is too low to duplicate a descriptor above FD_SETSIZE")
    resource.setrlimit(resource.RLIMIT_NOFILE, (hard, hard))
    try:
        read_fd, write_fd = os.pipe()
        high_fd = 1100
        os.dup2(read_fd, high_fd)
        try:
            with pytest.raises(ValueError):
                select.select([high_fd], [], [], 0.01)
            assert _fd_readable(high_fd, 0.01) is False
            os.write(write_fd, b"x")
            assert _fd_readable(high_fd, 0.01) is True
        finally:
            os.close(high_fd)
            os.close(write_fd)
    finally:
        resource.setrlimit(resource.RLIMIT_NOFILE, (soft, hard))


def test_fd_readable_reports_a_normal_descriptor():
    read_fd, write_fd = os.pipe()
    try:
        assert _fd_readable(read_fd, 0.01) is False
        os.write(write_fd, b"x")
        assert _fd_readable(read_fd, 0.01) is True
    finally:
        os.close(read_fd)
        os.close(write_fd)
