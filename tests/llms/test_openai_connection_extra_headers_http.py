"""Guard connection-header authentication for Responses requests against a loopback provider."""

from __future__ import annotations

import http.server
import json
import threading
from collections.abc import Iterator

import pytest

from omnigent.llms import Client
from omnigent.llms.types import Response, ResponseCompletedEvent

AUTH_HEADER = "Bearer connection-token"


class _FakeProvider(http.server.ThreadingHTTPServer):
    """Loopback OpenAI-compatible endpoint that accepts only ``AUTH_HEADER``.

    Any other request gets the provider's 401 body; the Authorization header
    seen per path is recorded in ``auth_seen``.
    """

    def __init__(self) -> None:
        self.auth_seen: dict[str, str | None] = {}
        super().__init__(("127.0.0.1", 0), _FakeProviderHandler)

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.server_address[1]}/v1"


class _FakeProviderHandler(http.server.BaseHTTPRequestHandler):
    server: _FakeProvider

    def _send(self, status: int, body: bytes, ctype: str = "application/json") -> None:
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length", 0))
        payload = json.loads(self.rfile.read(length) or b"{}")
        auth = self.headers.get("Authorization")
        self.server.auth_seen[self.path] = auth
        if auth != AUTH_HEADER:
            body = json.dumps(
                {
                    "error": {
                        "message": "Missing bearer authentication in header. "
                        "Expected 'Authorization: Bearer <token>' in header",
                        "type": "invalid_request_error",
                        "param": None,
                        "code": None,
                    }
                }
            ).encode()
            self._send(401, body)
            return
        if self.path.endswith("/responses"):
            if payload.get("stream"):
                self._send(200, _responses_sse_body(), "text/event-stream")
            else:
                self._send(200, json.dumps(_completed_response()).encode())
            return
        self._send(404, b"{}")

    def log_message(self, *args: object) -> None:  # keep pytest output clean
        pass


def _completed_response() -> dict[str, object]:
    return {
        "id": "resp-1",
        "object": "response",
        "status": "completed",
        "model": "gpt-5",
        "output": [
            {
                "id": "msg-1",
                "type": "message",
                "role": "assistant",
                "status": "completed",
                "content": [{"type": "output_text", "text": "hello from responses"}],
            }
        ],
        "usage": {"input_tokens": 1, "output_tokens": 1, "total_tokens": 2},
    }


def _responses_sse_body() -> bytes:
    """Minimal Responses-API SSE stream: one text delta, then completed."""
    completed = _completed_response()
    delta = {"type": "response.output_text.delta", "item_id": "msg-1", "delta": "hello"}
    return (
        f"event: response.output_text.delta\ndata: {json.dumps(delta)}\n\n"
        "event: response.completed\n"
        f"data: {json.dumps({'type': 'response.completed', 'response': completed})}\n\n"
    ).encode()


@pytest.fixture()
def provider() -> Iterator[_FakeProvider]:
    server = _FakeProvider()
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()
        thread.join(timeout=5)
        server.server_close()


def _connection(provider: _FakeProvider) -> dict[str, object]:
    """Authenticate only through ``extra_headers``, with no ``api_key``."""
    return {
        "base_url": provider.base_url,
        "extra_headers": {"Authorization": AUTH_HEADER},
    }


_INPUT = [{"role": "user", "content": [{"type": "input_text", "text": "hi"}]}]


async def test_responses_stream_carries_extra_headers_auth(
    provider: _FakeProvider,
) -> None:
    """Streaming ``/v1/responses`` authenticates with connection headers alone."""
    client = Client()
    stream = await client.responses.create(
        model="openai/gpt-5",
        input=_INPUT,
        stream=True,
        connection_params=_connection(provider),  # type: ignore[arg-type]
    )
    assert not isinstance(stream, Response)
    events = [event async for event in stream]

    assert provider.auth_seen["/v1/responses"] == AUTH_HEADER, (
        "the /v1/responses request must carry the connection's auth header; "
        f"the endpoint saw {provider.auth_seen['/v1/responses']!r}"
    )
    assert any(isinstance(event, ResponseCompletedEvent) for event in events)


async def test_responses_non_streaming_carries_extra_headers_auth(
    provider: _FakeProvider,
) -> None:
    """Non-streaming ``/v1/responses`` authenticates with connection headers alone."""
    client = Client()
    response = await client.responses.create(
        model="openai/gpt-5",
        input=_INPUT,
        stream=False,
        connection_params=_connection(provider),  # type: ignore[arg-type]
    )

    assert provider.auth_seen["/v1/responses"] == AUTH_HEADER, (
        "the /v1/responses request must carry the connection's auth header; "
        f"the endpoint saw {provider.auth_seen['/v1/responses']!r}"
    )
    assert isinstance(response, Response)
    assert response.output, "the parsed Response must carry the assistant output"
