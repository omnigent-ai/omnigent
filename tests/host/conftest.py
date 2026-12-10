"""Fixtures shared by the host tests."""

from __future__ import annotations

import threading

import pytest


@pytest.fixture(autouse=True)
def _one_usable_cpu(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep in-process host entry points from spawning a real zygote ahead of their imports.

    With one usable CPU the entry points leave the zygote start to the host,
    which these tests fake. Tests of the earlier start ask for ``early_zygotes``.
    """
    monkeypatch.setattr("omnigent.inner._proc.usable_cpu_count", lambda: 1)


class EarlyZygote:
    """A ``ZygoteManager`` stand-in that records its start and discard."""

    def __init__(self) -> None:
        self.started = threading.Event()
        self.discards = 0

    def start(self) -> None:
        """Record the background start."""
        self.started.set()

    def discard(self) -> None:
        """Record the entry point giving the zygote up."""
        self.discards += 1


@pytest.fixture
def early_zygotes(monkeypatch: pytest.MonkeyPatch) -> list[EarlyZygote]:
    """Two usable CPUs and an enabled zygote; returns each manager the entry point builds."""
    from omnigent.host import runner_zygote
    from omnigent.runner._zygote import ZYGOTE_ENABLED_ENV_VAR

    built: list[EarlyZygote] = []

    def _build() -> EarlyZygote:
        built.append(EarlyZygote())
        return built[-1]

    monkeypatch.setattr("omnigent.inner._proc.usable_cpu_count", lambda: 2)
    # The zygote is POSIX-only; pin the platform so the handoff runs everywhere.
    monkeypatch.setattr(runner_zygote, "IS_POSIX", True)
    monkeypatch.setenv(ZYGOTE_ENABLED_ENV_VAR, "1")
    monkeypatch.setattr(runner_zygote, "ZygoteManager", _build)
    return built
