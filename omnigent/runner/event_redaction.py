"""Keep runner credentials out of uploaded event output."""

from __future__ import annotations

import asyncio
import contextlib
import json
import re
from collections.abc import Iterator
from typing import Any, TypeVar, cast
from urllib.parse import urlsplit

import httpx
from starlette.types import ASGIApp, Message, Receive, Scope, Send

_REDACTED = "[REDACTED]"
_PRIVATE_KEY_BEGIN = re.compile(
    r"-----BEGIN (?P<label>(?:[A-Z0-9]+[ -])*PRIVATE KEY(?: BLOCK)?)-----",
)
_PEM_BEGIN = "-----BEGIN "
_EVENT_PATH = re.compile(r"/v1/sessions/[^/]+/events$")
_SSE_LINE_END = re.compile(rb"\r\n|\r|\n")
_SSE_FRAME_END = re.compile(rb"(?:\r\n|\r(?!\n)|\n){2}")
_THREAD_THRESHOLD = 64 * 1024
_Value = TypeVar("_Value")


def _sse_frame_boundaries(
    pending: bytearray, offset: int, limit: int
) -> Iterator[tuple[int, int]]:
    if pending.find(b"\r", offset, limit) < 0:
        while (boundary := pending.find(b"\n\n", offset, limit)) >= 0:
            offset = boundary + 2
            yield boundary, offset
    else:
        for match in _SSE_FRAME_END.finditer(pending, offset, limit):
            yield match.span()


def _strings(value: object) -> Iterator[str]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for key, child in value.items():
            yield from _strings(key)
            yield from _strings(child)
    elif isinstance(value, list):
        for child in value:
            yield from _strings(child)


class EventRedactor:
    """Copy only changed branches of an event, without logging its contents."""

    def __init__(self, binding_token: str | None, *additional_tokens: str | None) -> None:
        self.binding_token = binding_token
        self._tokens = tuple(
            sorted(
                dict.fromkeys(token for token in (binding_token, *additional_tokens) if token),
                key=len,
                reverse=True,
            )
        )

    def _redact_tokens(self, text: str) -> str:
        for token in self._tokens:
            text = text.replace(token, _REDACTED)
        return text

    def redact(self, value: _Value) -> _Value:
        """Preserve unchanged output and copy only branches containing credentials."""
        if isinstance(value, str):
            parts: list[str] | None = None
            end = 0
            while match := _PRIVATE_KEY_BEGIN.search(value, end):
                if parts is None:
                    parts = []
                prefix = value[end : match.start()]
                parts.extend((self._redact_tokens(prefix), _REDACTED))
                next_begin = value.find(_PEM_BEGIN, match.end())
                boundary = len(value) if next_begin < 0 else next_begin
                end_marker = f"-----END {match['label']}-----"
                # Bound each END lookup so unmatched BEGINs never rescan the suffix.
                # Clip END's shared dashes at BEGIN to preserve the next key's header.
                end_start = value.find(end_marker, match.end(), boundary + len(end_marker) - 1)
                end = boundary if end_start < 0 else min(boundary, end_start + len(end_marker))
            if parts is None:
                return cast("_Value", self._redact_tokens(value))
            parts.append(self._redact_tokens(value[end:]))
            return cast("_Value", "".join(parts))
        if isinstance(value, dict):
            updated = None
            for key, child in value.items():
                clean_key, clean_child = self.redact(key), self.redact(child)
                if clean_key is not key or clean_child is not child:
                    if updated is None:
                        updated = dict(value)
                    if clean_key != key:
                        updated.pop(key, None)
                    updated[clean_key] = clean_child
            return value if updated is None else cast("_Value", updated)
        if isinstance(value, list):
            clean_list = None
            for index, child in enumerate(value):
                clean_child = self.redact(child)
                if clean_child is not child:
                    if clean_list is None:
                        clean_list = list(value)
                    clean_list[index] = clean_child
            return value if clean_list is None else cast("_Value", clean_list)
        return value

    async def redact_event(self, value: _Value) -> _Value:
        # Keep large-output scans off the event-loop thread.
        if any(len(text) >= _THREAD_THRESHOLD for text in _strings(value)):
            return await asyncio.to_thread(self.redact, value)
        return self.redact(value)


# Startup owns this snapshot; clients opened later share it without reading env.
_runner_redactor: EventRedactor | None = None


def configure_runner_redaction(binding_token: str | None) -> None:
    """Install the startup snapshot shared by later upload clients."""
    global _runner_redactor
    if _runner_redactor is not None and not binding_token:
        return
    _runner_redactor = EventRedactor(binding_token)


def runner_event_redactor() -> EventRedactor | None:
    return _runner_redactor


def runner_binding_token() -> str | None:
    """Return the snapshot, consuming the launch environment on first use."""
    if _runner_redactor is None:
        from omnigent.runner._entry import _runner_tunnel_binding_token_from_env

        configure_runner_redaction(_runner_tunnel_binding_token_from_env())
    assert _runner_redactor is not None
    return _runner_redactor.binding_token


class EventUploadClient(httpx.AsyncClient):
    """Redact event posts before selecting HTTP or tunnel delivery."""

    def __init__(self, *, event_redactor: EventRedactor | None = None, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._event_redactor = event_redactor or runner_event_redactor()

    async def post(self, *args: Any, **kwargs: Any) -> httpx.Response:
        url = args[0] if args else kwargs.get("url")
        if (
            self._event_redactor is not None
            and isinstance(url, (str, httpx.URL))
            and _EVENT_PATH.search(urlsplit(str(url)).path)
        ):
            value = kwargs.get("json")
            content = kwargs.get("content")
            if value is None and isinstance(content, (bytes, str)):
                with contextlib.suppress(ValueError):
                    value = json.loads(content)
            if isinstance(value, (dict, list)):
                clean = await self._event_redactor.redact_event(value)
                if clean is not value:
                    kwargs = {**kwargs, "json": clean}
                    kwargs.pop("content", None)
                    if kwargs.get("headers") is not None:
                        headers = httpx.Headers(kwargs["headers"])
                        headers.pop("content-length", None)
                        kwargs["headers"] = headers
        return await self._post_event(*args, **kwargs)

    async def _post_event(self, *args: Any, **kwargs: Any) -> httpx.Response:
        return await super().post(*args, **kwargs)


class RunnerEventRedactionMiddleware:
    """Redact complete SSE frames, including replay and direct response output."""

    def __init__(self, app: ASGIApp, *, redactor: EventRedactor) -> None:
        self.app = app
        self.redactor = redactor

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        is_sse = False
        pending = bytearray()
        scan_offset = 0

        async def send_redacted(message: Message) -> None:
            nonlocal is_sse, scan_offset
            if message["type"] == "http.response.start":
                is_sse = any(
                    name.lower() == b"content-type"
                    and value.lower().startswith(b"text/event-stream")
                    for name, value in message.get("headers", [])
                )
                if is_sse:
                    message = {
                        **message,
                        "headers": [
                            (name, value)
                            for name, value in message.get("headers", [])
                            if name.lower() != b"content-length"
                        ],
                    }
            elif message["type"] == "http.response.body" and is_sse:
                pending.extend(message.get("body", b""))
                # A trailing CR may be the first byte of a split CRLF.
                limit = len(pending) - int(
                    message.get("more_body", False) and pending.endswith(b"\r")
                )
                output = []
                start = 0
                for end, boundary_end in _sse_frame_boundaries(pending, scan_offset, limit):
                    frame = bytes(pending[start:end])
                    clean = await self._redact_frame(frame)
                    separator = bytes(pending[end:boundary_end]) if clean is frame else b"\n\n"
                    output.append(clean + separator)
                    start = boundary_end
                if start:
                    del pending[:start]
                # Only a boundary crossing the chunk edge needs another look.
                scan_offset = max(0, limit - start - 3)
                if not message.get("more_body", False) and pending:
                    output.append(await self._redact_frame(bytes(pending)))
                    pending.clear()
                    scan_offset = 0
                message = {**message, "body": b"".join(output)}
            await send(message)

        await self.app(scope, receive, send_redacted)

    async def _redact_frame(self, frame: bytes) -> bytes:
        if b"data" not in frame:
            return frame
        lines = frame.split(b"\n") if b"\r" not in frame else _SSE_LINE_END.split(frame)
        data_indices = []
        values = []
        for index, line in enumerate(lines):
            if line == b"data" or line.startswith(b"data:"):
                data_indices.append(index)
                values.append(line[6:] if line[5:6] == b" " else line[5:])
        if not data_indices:
            return frame
        payload = b"\n".join(values).decode("utf-8", errors="surrogateescape")
        if payload == "[DONE]":
            return frame
        try:
            event = json.loads(payload)
        except ValueError:
            clean_text = await self.redactor.redact_event(payload)
            if clean_text is payload:
                return frame
        else:
            clean = await self.redactor.redact_event(event)
            if clean is event:
                return frame
            clean_text = json.dumps(clean)
        # Consolidate data at its first position, retaining the other fields' order.
        first = data_indices[0]
        remaining = set(data_indices[1:])
        lines = [line for index, line in enumerate(lines) if index not in remaining]
        lines[first : first + 1] = [
            b"data: " + line.encode("utf-8", errors="surrogateescape")
            for line in clean_text.split("\n")
        ]
        return b"\n".join(lines)
