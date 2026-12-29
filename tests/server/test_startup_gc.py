"""Guards that the startup GC pause only undoes what it did, from any exit path."""

from __future__ import annotations

import gc
from collections.abc import Iterator

import pytest

from omnigent.server import startup_gc


@pytest.fixture(autouse=True)
def _restore_gc(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setattr(startup_gc, "_paused", False)
    was_enabled = gc.isenabled()
    yield
    gc.enable() if was_enabled else gc.disable()


def test_pause_turns_gc_off_and_resume_turns_it_back_on() -> None:
    gc.enable()
    assert startup_gc.pause_for_startup() is True
    assert not gc.isenabled()
    startup_gc.resume_after_startup()
    assert gc.isenabled()


def test_a_process_that_disabled_gc_keeps_it_disabled() -> None:
    gc.disable()
    assert startup_gc.pause_for_startup() is False
    startup_gc.resume_after_startup()
    assert not gc.isenabled(), "resume enabled a collector this module never paused"


def test_resume_is_idempotent_and_never_overrides_a_later_disable() -> None:
    gc.enable()
    startup_gc.pause_for_startup()
    startup_gc.resume_after_startup()
    gc.disable()  # The embedder turns it off after startup.
    startup_gc.resume_after_startup()
    assert not gc.isenabled()


def test_a_second_pause_is_not_taken_while_one_is_held() -> None:
    gc.enable()
    assert startup_gc.pause_for_startup() is True
    assert startup_gc.pause_for_startup() is False
    startup_gc.resume_after_startup()
    assert gc.isenabled()
