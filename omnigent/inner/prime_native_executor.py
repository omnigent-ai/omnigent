"""Executor that bridges Omnigent web-chat turns into the native Prime Agent TUI."""

from __future__ import annotations

import asyncio
import logging
import os
from collections.abc import AsyncIterator
from pathlib import Path

from omnigent.harnesses.prime_native.bridge import (
    BRIDGE_DIR_ENV_VAR,
    PrimeInputNotSent,
    inject_user_message,
)
from omnigent.inner.executor import (
    EnqueuedContent,
    Executor,
    ExecutorConfig,
    ExecutorError,
    ExecutorEvent,
    Message,
    ToolSpec,
    TurnComplete,
    describe_exception,
)
from omnigent.inner.native_attachments import attachment_reference_line

logger = logging.getLogger(__name__)


class PrimeNativeExecutor(Executor):
    """Harness-side executor for ``omnigent prime`` / ``omnigent prime-agent`` turns."""

    def __init__(self, bridge_dir: Path | None = None) -> None:
        self._bridge_dir = bridge_dir or _bridge_dir_from_env()
        self._inject_lock = asyncio.Lock()

    def supports_streaming(self) -> bool:
        return False

    def supports_live_message_queue(self) -> bool:
        return True

    async def enqueue_session_message(self, session_key: str, content: EnqueuedContent) -> bool:
        del session_key
        text = _content_to_text(content, self._bridge_dir)
        if not text:
            return False
        async with self._inject_lock:
            await asyncio.to_thread(inject_user_message, self._bridge_dir, text, steer=True)
        return True

    async def run_turn(
        self,
        messages: list[Message],
        tools: list[ToolSpec],
        system_prompt: str,
        config: ExecutorConfig | None = None,
    ) -> AsyncIterator[ExecutorEvent]:
        del tools, system_prompt, config
        text = _latest_user_text(messages, self._bridge_dir)
        if not text:
            yield TurnComplete()
            return
        try:
            async with self._inject_lock:
                await asyncio.to_thread(inject_user_message, self._bridge_dir, text, steer=False)
        except (PrimeInputNotSent, OSError, RuntimeError) as exc:
            logger.warning("prime-native injection failed: %s", exc)
            yield ExecutorError(message=describe_exception(exc))
            return
        yield TurnComplete()


def _bridge_dir_from_env() -> Path:
    raw = os.environ.get(BRIDGE_DIR_ENV_VAR, "").strip()
    if not raw:
        raise RuntimeError(f"{BRIDGE_DIR_ENV_VAR} is not set for prime-native executor")
    return Path(raw)


def _latest_user_text(messages: list[Message], bridge_dir: Path) -> str:
    for msg in reversed(messages):
        if msg.get("role") == "user":
            return _content_to_text(msg.get("content"), bridge_dir)
    return ""


def _content_to_text(content: object, bridge_dir: Path) -> str:
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict):
                itype = item.get("type")
                if itype in ("text", "input_text"):
                    t = item.get("text")
                    if isinstance(t, str) and t:
                        parts.append(t)
                else:
                    ref = attachment_reference_line(item, bridge_dir)
                    if ref:
                        parts.append(ref)
        return "\n".join(parts).strip()
    return str(content).strip() if content is not None else ""
