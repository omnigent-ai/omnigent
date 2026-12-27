"""Verify the mock's paced text reaches the same SDK used by the web harness."""

import sys
import textwrap
from pathlib import Path

import httpx
import pytest
from agents import Agent, OpenAIResponsesModel, RunConfig, Runner
from openai import AsyncOpenAI

from tests.server.integration.test_mock_tool_routing_http import mock_http_url  # noqa: F401


@pytest.fixture(scope="module")
def mock_send_times(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return tmp_path_factory.mktemp("mock-streaming") / "send-times.txt"


@pytest.fixture(scope="module")
def mock_server_command(mock_send_times: Path) -> list[str]:
    # Record completed ASGI sends in the server process, outside the SDK's loop.
    script = textwrap.dedent("""\
        import sys
        import time
        import uvicorn
        from tests.server.integration import mock_llm_server

        async def observed_app(scope, receive, send):
            async def observed_send(message):
                await send(message)
                sent_at = time.monotonic()
                events = message.get("body", b"").split(b"\\n\\n")
                deltas = [event for event in events
                          if event.startswith(b"event: response.output_text.delta\\n")]
                if deltas:
                    with open(sys.argv[1], "a") as log:
                        log.writelines(f"{sent_at}\\n" for _ in deltas)
            await mock_llm_server.app(scope, receive, observed_send)

        mock_llm_server.ReportingServer(
            uvicorn.Config(observed_app, host="127.0.0.1", port=int(sys.argv[2]),
                           log_level="warning")
        ).run()
    """)
    return [sys.executable, "-c", script, str(mock_send_times)]


@pytest.mark.parametrize("chunk_delay", [0, 0.02])
async def test_responses_sdk_receives_text_before_completion(
    mock_http_url: str,  # noqa: F811
    chunk_delay: float,
    mock_send_times: Path,
) -> None:
    text = "  First line.\n\nSecond  line\twith spacing.\n"
    mock_send_times.write_text("")
    async with httpx.AsyncClient(trust_env=False, timeout=10) as http:
        configured = await http.post(
            f"{mock_http_url}/mock/configure",
            json={"responses": [{"text": text, "stream": True, "chunk_delay": chunk_delay}]},
        )
        configured.raise_for_status()
        async with AsyncOpenAI(
            base_url=f"{mock_http_url}/v1", api_key="mock", http_client=http
        ) as client:
            result = Runner.run_streamed(
                Agent(name="stream-test", model=OpenAIResponsesModel("mock-model", client)),
                input="Write an answer.",
                run_config=RunConfig(tracing_disabled=True),
            )
            deltas: list[str] = []
            item_id = None
            completed = False
            sequence_numbers: list[int] = []
            async for event in result.stream_events():
                if event.type != "raw_response_event":
                    continue
                data = event.data
                assert data.type is not None, "Every event must identify its type to the SDK"
                sequence_numbers.append(data.sequence_number)
                if data.type == "response.output_item.added":
                    item_id = data.item.id
                    assert data.item.status == "in_progress"
                    assert data.item.content == []
                elif data.type == "response.output_text.delta":
                    assert not completed
                    assert item_id is not None and data.item_id == item_id
                    assert data.output_index == data.content_index == 0
                    deltas.append(data.delta)
                elif data.type == "response.completed":
                    assert len(deltas) > 1
                    assert "".join(deltas) == text
                    completed = True

            assert completed
            assert result.final_output == text
            assert sequence_numbers == list(range(len(sequence_numbers)))
            if chunk_delay:
                # A delayed SDK reader can drain correctly paced deltas in one batch.
                sent_at = [float(line) for line in mock_send_times.read_text().splitlines()]
                assert len(sent_at) == len(deltas)
                assert sent_at[-1] - sent_at[0] >= chunk_delay * (len(sent_at) - 1) * 0.8
