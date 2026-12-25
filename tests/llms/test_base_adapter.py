"""Tests for llms.adapters.base — ABC enforcement."""

from collections.abc import AsyncIterator
from typing import Any

from omnigent.llms.adapters.base import BaseAdapter


def test_concrete_subclass_can_be_instantiated() -> None:
    """A complete subclass that implements chat_completions can be instantiated."""

    class ConcreteAdapter(BaseAdapter):
        async def chat_completions(
            self,
            messages: list[dict[str, Any]],
            model: str,
            tools: list[dict[str, Any]] | None,
            stream: bool,
            extra: dict[str, Any],
            *,
            connection_params: dict[str, str] | None = None,
            timeout: int | None = None,
        ) -> dict[str, Any] | AsyncIterator[dict[str, Any]]:
            return {"choices": []}

    adapter = ConcreteAdapter()
    assert isinstance(adapter, BaseAdapter)
