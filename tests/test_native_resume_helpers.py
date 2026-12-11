"""Unit coverage for background native CLI process cleanup."""

from __future__ import annotations

import contextlib
import os
import sys
import threading

import pytest


@pytest.mark.posix_only
def test_terminate_joins_the_reader_before_releasing_its_descriptor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tests.e2e import _native_resume_helpers as helpers

    entered = threading.Event()
    release = threading.Event()
    readers: list[threading.Thread] = []
    read_fd, write_fd = os.pipe()

    def blocked_select(*_args: object) -> tuple[list[int], list[int], list[int]]:
        readers.append(threading.current_thread())
        entered.set()
        assert release.wait(5), "The reader was never released."
        return [], [], []

    monkeypatch.setattr(helpers.pty, "fork", lambda: (123456789, read_fd))
    monkeypatch.setattr(helpers.os, "kill", lambda *_args: None)
    monkeypatch.setattr(helpers, "_reap", lambda _pid: None)
    monkeypatch.setattr(helpers.select, "select", blocked_select)
    handle = helpers.spawn_cli_background([sys.executable], env={})
    try:
        assert entered.wait(5), "The reader did not start."
        reader = readers[0]
        real_join = reader.join

        def release_and_join(timeout: float | None = None) -> None:
            # The descriptor must remain open until the reader has stopped using it.
            os.fstat(read_fd)
            release.set()
            assert timeout == 5
            real_join(timeout)

        monkeypatch.setattr(reader, "join", release_and_join)
        handle.terminate()
        assert not reader.is_alive(), "The reader can consume a reused descriptor."
    finally:
        release.set()
        if readers:
            threading.Thread.join(readers[0], 5)
        os.close(write_fd)
        with contextlib.suppress(OSError):
            os.close(read_fd)


@pytest.mark.posix_only
def test_repeated_termination_leaves_a_reused_descriptor_open(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tests.e2e import _native_resume_helpers as helpers

    read_fd, write_fd = os.pipe()
    monkeypatch.setattr(helpers.os, "kill", lambda *_args: None)
    monkeypatch.setattr(helpers, "_reap", lambda _pid: None)
    handle = helpers.PtyHandle(pid=123456789, fd=read_fd)
    handle.terminate()
    reused_fd = os.dup(write_fd)
    try:
        assert reused_fd == read_fd
        handle.terminate()
        os.fstat(reused_fd)
    finally:
        os.close(write_fd)
        with contextlib.suppress(OSError):
            os.close(reused_fd)
