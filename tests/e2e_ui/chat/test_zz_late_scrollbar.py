"""Diagnosis only, never merged: the real test when a step in the terminal view is late."""

from __future__ import annotations

import pytest

from tests.e2e_ui.chat import test_hidden_terminal_scrollbar as real
from tests.e2e_ui.chat.test_hidden_terminal_scrollbar import (  # noqa: F401
    terminal_scrollbar_session,
    test_hidden_terminal_scrollbar_never_paints_over_foreground,
)

_BUSY = """() => setTimeout(() => {
  const end = performance.now() + 1500;
  while (performance.now() < end);
}, 30)"""


@pytest.fixture(autouse=True, params=["late-read", "busy-page"])
def _late(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    emit = real._emit_output

    def late_emit(page, surface, socket) -> None:
        shown = surface.get_attribute("data-visible") == "true"
        if shown and request.param == "busy-page":
            page.evaluate(_BUSY)
        emit(page, surface, socket)
        if shown and request.param == "late-read":
            page.wait_for_timeout(600)

    monkeypatch.setattr(real, "_emit_output", late_emit)
