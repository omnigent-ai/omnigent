"""Shared fakes for the Codex hook-review mirror tests."""

from __future__ import annotations

import asyncio
import contextlib
import re
from collections.abc import Callable
from typing import Any

from omnigent.harnesses.codex_native import permissions
from tests._helpers.polling import poll_until_async

HOOK_REVIEW_SCREEN = (
    "Hooks need review\n"
    "3 hooks are new or changed.\n"
    "› 1. Review hooks\n"
    "  2. Trust all and continue\n"
    "  3. Continue without trusting (hooks won't run)\n"
)

# The same menu when Codex counts a single hook.
ONE_HOOK_REVIEW_SCREEN = HOOK_REVIEW_SCREEN.replace("3 hooks are", "1 hook is")


class HookReviewTerminal:
    """
    Terminal stand-in that renders Codex's review menu and records key presses.

    Pressing Enter sets :attr:`answered` and shows an idle screen. The fake
    pane notifies idle listeners only when :meth:`pane_went_quiet` is called.

    :param screens: Screens returned by successive reads; the last one repeats. An
        exception in place of a screen is raised by that read.
    """

    def __init__(self, *screens: str | Exception) -> None:
        self.screens = list(screens)
        self.sent: list[str] = []
        self.selected_option = 1
        self.reads = 0
        self.answered = asyncio.Event()
        self._idle_listeners: list[Callable[[], None]] = []

    async def read(self, *, join_wrapped: bool) -> dict[str, str]:
        assert join_wrapped
        self.reads += 1
        screen = self.screens.pop(0) if len(self.screens) > 1 else self.screens[0]
        if isinstance(screen, Exception):
            raise screen
        if "Hooks need review" in screen:
            lines = []
            for line in screen.splitlines():
                match = re.match(r"\s*[›>❯]?\s*(\d+)\.(.*)", line)
                if match:
                    option = int(match.group(1))
                    marker = "›" if option == self.selected_option else " "
                    line = f"{marker} {option}.{match.group(2)}"
                lines.append(line)
            screen = "\n".join(lines)
        return {"screen": screen}

    async def send(self, *, keys: str) -> dict[str, str]:
        self.sent.append(keys)
        if keys == "Down":
            self.selected_option += 1
        elif keys == "Up":
            self.selected_option -= 1
        elif keys.isdigit():
            self.selected_option = int(keys)
        elif keys == "Enter":
            self.screens = ["Codex is ready"]
            self.answered.set()
        return {"status": "sent"}

    def add_idle_listener(self, callback: Callable[[], None]) -> Callable[[], None]:
        self._idle_listeners.append(callback)
        return lambda: self._idle_listeners.remove(callback)

    def pane_went_quiet(self) -> None:
        """Fire the idle edge the real watcher thread would fire."""
        for callback in list(self._idle_listeners):
            callback()


async def run_hook_review_mirror_until(done: Callable[[], object], **kwargs: Any) -> None:
    """
    Run the mirror until *done* holds, then stop it.

    The supervisor watches for the session's lifetime, so it never returns on
    its own. An error raised inside it is re-raised here.

    :param done: Condition that ends the run, e.g. ``lambda: terminal.answered.is_set()``.
    :param kwargs: Arguments for ``supervise_codex_hook_review_mirror``.
    """
    supervisor = asyncio.create_task(permissions.supervise_codex_hook_review_mirror(**kwargs))
    try:
        await poll_until_async(lambda: done() or supervisor.done(), timeout_s=5.0)
        if supervisor.done():
            supervisor.result()
    finally:
        supervisor.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await supervisor
