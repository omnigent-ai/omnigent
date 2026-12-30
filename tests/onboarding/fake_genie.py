"""Put the scripted fake ``genie`` (:mod:`fake_genie_app_server`) where Omnigent finds Genie."""

from __future__ import annotations

import contextlib
import json
import signal
import sys
import threading
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from tests.onboarding.fake_genie_app_server import genie_config_text

if TYPE_CHECKING:
    import pytest

_SCRIPT = Path(__file__).with_name("fake_genie_app_server.py")


@dataclass(frozen=True)
class FakeGenie:
    """A fake ``genie`` executable and what it saw."""

    binary: str
    scenario_path: Path
    log: Path
    genie_home: Path

    def calls(self) -> list[dict[str, Any]]:
        """Return the Genie requests every app-server received after ``initialize``, in order."""
        if not self.log.exists():
            return []
        messages = [json.loads(line) for line in self.log.read_text().splitlines()]
        return [
            {"method": message["method"], "params": message.get("params")}
            for message in messages
            if "id" in message and message["method"] != "initialize"
        ]

    def methods(self) -> list[str]:
        """Return the methods of :meth:`calls`."""
        return [call["method"] for call in self.calls()]

    def profile_names(self) -> list[str]:
        """Return the profiles Genie lists now, including ones its sign-ins created."""
        scenario = json.loads(self.scenario_path.read_text())
        return [profile["name"] for profile in scenario.get("profiles", [])]

    def use(self, profile: str, host: str) -> None:
        """Write the config Genie keeps once it uses *profile*, as a signed-in Genie has."""
        self.genie_home.mkdir(parents=True, exist_ok=True)
        (self.genie_home / "config.toml").write_text(genie_config_text(profile, host))


def install_fake_genie(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, scenario: dict[str, Any]
) -> FakeGenie:
    """Script the fake and make it the ``genie`` Omnigent runs (``OMNIGENT_GENIE_PATH``).

    Also points ``GENIE_HOME`` at *tmp_path*, so neither Omnigent nor the fake
    touches the machine's ``~/.genie``.
    """
    scenario_path = tmp_path / "genie-scenario.json"
    scenario_path.write_text(json.dumps(scenario))
    log = tmp_path / "genie-requests.jsonl"
    binary = tmp_path / "fake-bin" / "genie"
    binary.parent.mkdir(exist_ok=True)
    binary.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{_SCRIPT}" "$@"\n')
    binary.chmod(0o755)
    genie_home = tmp_path / "genie-home"
    monkeypatch.setenv("FAKE_GENIE_SCENARIO", str(scenario_path))
    monkeypatch.setenv("FAKE_GENIE_LOG", str(log))
    monkeypatch.setenv("GENIE_HOME", str(genie_home))
    monkeypatch.setenv("OMNIGENT_GENIE_PATH", str(binary))
    return FakeGenie(str(binary), scenario_path, log, genie_home)


@contextlib.contextmanager
def ctrl_c_once(ready: Callable[[], bool], timeout_s: float = 10.0) -> Iterator[None]:
    """Press Ctrl-C (SIGINT to the main thread) once *ready* is true, as a person would.

    Meanwhile SIGINT is set to raise KeyboardInterrupt, as in a terminal, whatever
    the test runner had set, so ``asyncio.run`` turns it into a cancel.
    """
    previous = signal.signal(signal.SIGINT, signal.default_int_handler)
    previous_nudge = signal.signal(signal.SIGUSR1, lambda *_: None)
    done = threading.Event()
    main_thread = threading.main_thread().ident
    assert main_thread is not None

    def _press() -> None:
        deadline = time.monotonic() + timeout_s
        while not ready():
            if time.monotonic() > deadline:
                return
            time.sleep(0.01)
        signal.pthread_kill(main_thread, signal.SIGINT)
        # A SIGINT that lands just before the main thread blocks stays unhandled until
        # something wakes that thread, so keep waking it with a signal that does nothing.
        while not done.wait(0.05):
            signal.pthread_kill(main_thread, signal.SIGUSR1)

    presser = threading.Thread(target=_press, daemon=True)
    presser.start()
    try:
        yield
    finally:
        done.set()
        presser.join(timeout_s)
        signal.signal(signal.SIGUSR1, previous_nudge)
        signal.signal(signal.SIGINT, previous)
