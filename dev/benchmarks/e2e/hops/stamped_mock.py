"""The repo's mock LLM, unchanged except that SSE body yields are time-stamped.

Wraps ``paced_sse`` so the instant each SSE chunk is handed to the ASGI server
is logged to the hops tap (``mock-<pid>.jsonl``). Inbound request times come
from the tap's FastAPI hook. Usage: ``python stamped_mock.py <port>``.
"""

from __future__ import annotations

import json
import os
import sys
import time

import uvicorn

from tests.server.integration import mock_llm_server as mock

_TAP_DIR = os.environ.get("HOPS_TAP_DIR")
_log = (
    open(os.path.join(_TAP_DIR, f"mockbody-{os.getpid()}.jsonl"), "a", buffering=1)  # noqa: SIM115
    if _TAP_DIR
    else None
)
_original_paced_sse = mock.paced_sse


async def _stamped_paced_sse(sse_body: str, chunk_delay: float):
    kind = "tool" if '"function_call"' in sse_body else "text"
    deltas = sse_body.count("response.output_text.delta") // 2
    async for chunk in _original_paced_sse(sse_body, chunk_delay):
        if _log is not None:
            _log.write(
                json.dumps(
                    {"k": "mock_yield", "t": time.time_ns(), "kind": kind, "deltas": deltas}
                )
                + "\n"
            )
        yield chunk


mock.paced_sse = _stamped_paced_sse

if __name__ == "__main__":
    mock.ReportingServer(
        uvicorn.Config(mock.app, host="127.0.0.1", port=int(sys.argv[1]), log_level="warning")
    ).run()
