"""Tests for :mod:`omnigent.inner.terminal_paste`."""

from __future__ import annotations

import shlex
from typing import Any

import pytest

from omnigent.inner.terminal_paste import paste_image_paths


def test_image_paths_are_pasted_quoted_without_enter(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[list[str], dict[str, Any]]] = []
    monkeypatch.setattr(
        "subprocess.run", lambda command, **kwargs: calls.append((command, kwargs))
    )
    paths = ["/tmp/one.png", "/tmp/image cache/two's image.png"]

    paste_image_paths("/tmp/tmux.sock", "main", paths)

    assert len(calls) == 1
    command, options = calls[0]
    assert command[:3] == ["tmux", "-S", "/tmp/tmux.sock"]
    assert command[3:6] == ["load-buffer", "-b", command[5]]
    assert command[6:] == ["-", ";", "paste-buffer", "-p", "-d", "-b", command[5], "-t", "main"]
    assert shlex.split(options["input"].decode()) == paths
    assert options["input"].endswith(b" ")
    assert b"\r" not in options["input"] and b"\n" not in options["input"]
    assert options["check"] is True
    assert options["timeout"] > 0


@pytest.mark.parametrize(
    "paths", [[], [""], ["/tmp/a\n.png"], ["/tmp/a\x1b.png"], ["/tmp/a\x85.png"]]
)
def test_unusable_image_paths_are_refused_before_tmux(
    paths: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[object] = []
    monkeypatch.setattr("subprocess.run", lambda *args, **kwargs: calls.append(args))
    with pytest.raises(ValueError):
        paste_image_paths("/tmp/tmux.sock", "main", paths)
    assert calls == []
