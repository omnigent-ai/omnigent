"""A loopback OpenAI-compatible server for the DeepSeek Harness live smoke.

It answers ``/v1/models`` and ``/v1/chat/completions`` with a scripted SSE
stream carrying reasoning, a tool call and a final answer, so a real
``dsh --profile sdk`` can be driven end to end with no API key and no network.
"""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any


def _sse(payload: dict[str, Any]) -> bytes:
    return f"data: {json.dumps(payload)}\n\n".encode()


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    # The script lives on the server instance so a test can inspect what the
    # harness actually sent.
    def _server_state(self) -> dict[str, Any]:
        return self.server.state  # type: ignore[attr-defined]

    def log_message(self, format: str, *args: Any) -> None:
        return None

    def do_GET(self) -> None:
        if self.path.rstrip("/").endswith("/models"):
            body = json.dumps(
                {
                    "object": "list",
                    "data": [{"id": self._server_state()["model"], "object": "model"}],
                }
            ).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        self.send_error(404)

    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b"{}"
        state = self._server_state()
        try:
            request = json.loads(raw)
        except json.JSONDecodeError:
            request = {}
        state["requests"].append(request)

        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "keep-alive")
        self.end_headers()
        model = state["model"]
        turn = len(state["requests"])
        first = {
            "id": "chatcmpl-1",
            "object": "chat.completion.chunk",
            "model": model,
            "choices": [{"index": 0, "delta": {"role": "assistant"}, "finish_reason": None}],
        }
        self.wfile.write(_sse(first))
        if turn == 1 and state["tool_name"]:
            # First turn: reason, then ask for the bridged tool.
            self.wfile.write(
                _sse(
                    {
                        "id": "chatcmpl-1",
                        "object": "chat.completion.chunk",
                        "model": model,
                        "choices": [
                            {
                                "index": 0,
                                "delta": {"reasoning_content": "checking the bridged tool"},
                                "finish_reason": None,
                            }
                        ],
                    }
                )
            )
            self.wfile.write(
                _sse(
                    {
                        "id": "chatcmpl-1",
                        "object": "chat.completion.chunk",
                        "model": model,
                        "choices": [
                            {
                                "index": 0,
                                "delta": {
                                    "tool_calls": [
                                        {
                                            "index": 0,
                                            "id": "call_live_1",
                                            "type": "function",
                                            "function": {
                                                "name": state["tool_name"],
                                                "arguments": state["tool_arguments"],
                                            },
                                        }
                                    ]
                                },
                                "finish_reason": None,
                            }
                        ],
                    }
                )
            )
            self.wfile.write(
                _sse(
                    {
                        "id": "chatcmpl-1",
                        "object": "chat.completion.chunk",
                        "model": model,
                        "choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}],
                        "usage": {"prompt_tokens": 11, "completion_tokens": 3, "total_tokens": 14},
                    }
                )
            )
        else:
            self.wfile.write(
                _sse(
                    {
                        "id": "chatcmpl-1",
                        "object": "chat.completion.chunk",
                        "model": model,
                        "choices": [
                            {
                                "index": 0,
                                "delta": {"content": state["answer"]},
                                "finish_reason": None,
                            }
                        ],
                    }
                )
            )
            self.wfile.write(
                _sse(
                    {
                        "id": "chatcmpl-1",
                        "object": "chat.completion.chunk",
                        "model": model,
                        "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                        "usage": {"prompt_tokens": 13, "completion_tokens": 5, "total_tokens": 18},
                    }
                )
            )
        self.wfile.write(b"data: [DONE]\n\n")
        self.wfile.flush()


class MockOpenAIServer:
    """A loopback OpenAI-compatible endpoint on an ephemeral port.

    :param model: Model id the endpoint claims to serve.
    :param answer: Final assistant text.
    :param tool_name: Tool the first turn asks for, or ``""`` to answer at once.
    """

    def __init__(
        self,
        *,
        model: str,
        answer: str = "live round trip",
        tool_name: str | None = "",
        tool_arguments: str = "{}",
    ) -> None:
        self._server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self._server.state = {  # type: ignore[attr-defined]
            "model": model,
            "answer": answer,
            "tool_name": tool_name,
            "tool_arguments": tool_arguments,
            "requests": [],
        }
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    @property
    def base_url(self) -> str:
        host, port = self._server.server_address[:2]
        return f"http://{host}:{port}/v1"

    @property
    def requests(self) -> list[dict[str, Any]]:
        return self._server.state["requests"]  # type: ignore[attr-defined]

    def __enter__(self) -> MockOpenAIServer:
        self._thread.start()
        return self

    def __exit__(self, *_exc: object) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=5)
