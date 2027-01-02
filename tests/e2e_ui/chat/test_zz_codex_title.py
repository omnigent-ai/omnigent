"""Diagnosis only, never merged: the old-model test, with the turn held back by its hook so that
any title request reaches the model first."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from tests.e2e_ui import conftest as fixtures
from tests.e2e_ui.chat.test_codex_old_model_startup import (  # noqa: F401
    test_codex_old_model_does_not_block_first_web_message,
)


@pytest.fixture(autouse=True, scope="module")
def _slow_prompt_hook() -> Any:
    original: Callable[..., Path] = fixtures._write_codex_unknown_version_shim

    def write(server_tmp: Path, *args: Any, **kwargs: Any) -> Path:
        hooks = server_tmp / "source-codex-home" / "hooks.json"
        text = hooks.read_text(encoding="utf-8")
        assert "/usr/bin/true" in text
        hooks.write_text(
            text.replace("/usr/bin/true", "grep -q user_message || sleep 12"), encoding="utf-8"
        )
        return original(server_tmp, *args, **kwargs)

    fixtures._write_codex_unknown_version_shim = write
    yield
    fixtures._write_codex_unknown_version_shim = original
