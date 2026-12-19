"""Import and rebuild a clipped MCP result through real CLI, HTTP and disk boundaries."""

from __future__ import annotations

import base64
import json
import re
import subprocess
import sys
import uuid
from pathlib import Path

import httpx

from omnigent.runtime.mcp_tool_result import encode_mcp_image_result
from tests._helpers.claude_compaction import claude_record
from tests._helpers.live_server import isolated_process_env

_RESUME_TRANSCRIPT = """
import asyncio
import json
import sys
from pathlib import Path

import httpx

from omnigent.harnesses.claude_native.main import _ensure_local_claude_resume_transcript
from omnigent.runtime import tool_result_replay

async def main():
    async with httpx.AsyncClient(base_url=sys.argv[1], trust_env=False) as client:
        target = await _ensure_local_claude_resume_transcript(
            client,
            session_id=sys.argv[2],
            external_session_id=sys.argv[3],
            workspace=Path(sys.argv[4]),
            bridge_dir=Path(sys.argv[5]),
        )
    assert target is not None
    print(json.dumps({"path": str(target), "source": tool_result_replay.__file__}))

asyncio.run(main())
"""


def test_imported_clipped_result_cold_resumes_without_losing_complete_blocks(
    live_server: str, tmp_path: Path
) -> None:
    source_id = str(uuid.uuid4())
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    text_blocks: list[dict[str, object]] = [
        {"type": "text", "text": f"retained row {index}"} for index in range(128)
    ]
    payload = base64.b64encode(b"\x89PNG\r\n\x1a\n" + b"x" * 300_000).decode()
    envelope = encode_mcp_image_result(
        [*text_blocks, {"type": "image", "data": payload, "mimeType": "image/png"}],
        is_error=True,
    )
    # Older stores clipped envelopes in place, leaving readable blocks before a partial image.
    output = envelope[:192_000] + "[truncated by conversation-store]"
    records = [
        claude_record("user", "request", None, "inspect the snapshot", session_id=source_id),
        claude_record(
            "assistant",
            "call",
            "request",
            [{"type": "tool_use", "id": "call-1", "name": "snapshot", "input": {}}],
            session_id=source_id,
        ),
        claude_record(
            "user",
            "result",
            "call",
            [{"type": "tool_result", "tool_use_id": "call-1", "content": output}],
            session_id=source_id,
        ),
    ]
    records[0]["cwd"] = str(workspace)
    source_home = tmp_path / "source-claude"
    transcript = source_home / "projects" / "-workspace" / f"{source_id}.jsonl"
    transcript.parent.mkdir(parents=True)
    transcript.write_text("".join(json.dumps(record) + "\n" for record in records))
    env = isolated_process_env(
        tmp_path / "home",
        {"CLAUDE_CONFIG_DIR": str(source_home), "OMNIGENT_SKIP_WEB_UI": "true"},
        base_env={},
    )
    imported = subprocess.run(
        [
            sys.executable,
            "-m",
            "omnigent.cli",
            "import",
            "--harness",
            "claude",
            "--session",
            source_id,
            "--server",
            live_server,
        ],
        env=env,
        capture_output=True,
        text=True,
        timeout=45,
    )
    (tmp_path / "import.log").write_text(imported.stdout + imported.stderr)
    assert imported.returncode == 0, imported.stdout + imported.stderr
    match = re.search(r"into \S+/c/(\S+)", imported.stdout)
    assert match is not None, imported.stdout
    session_id = match.group(1)
    with httpx.Client(base_url=live_server, trust_env=False, timeout=30) as client:
        page = client.get(f"/v1/sessions/{session_id}/items")
        page.raise_for_status()
    stored = page.json()["data"]
    assert [item["type"] for item in stored] == [
        "message",
        "function_call",
        "function_call_output",
    ]
    assert stored[-1]["output"] == output

    resumed_home = tmp_path / "resumed-claude"
    rebuilt = subprocess.run(
        [
            sys.executable,
            "-c",
            _RESUME_TRANSCRIPT,
            live_server,
            session_id,
            source_id,
            str(workspace),
            str(tmp_path / "bridge"),
        ],
        env={**env, "CLAUDE_CONFIG_DIR": str(resumed_home)},
        capture_output=True,
        text=True,
        timeout=45,
    )
    (tmp_path / "resume.log").write_text(rebuilt.stdout + rebuilt.stderr)
    assert rebuilt.returncode == 0, rebuilt.stdout + rebuilt.stderr
    result = json.loads(rebuilt.stdout)
    repo = Path(__file__).resolve().parents[2]
    assert Path(result["source"]).resolve() == repo / "omnigent/runtime/tool_result_replay.py"
    target = Path(result["path"])
    assert target.is_relative_to(resumed_home)
    restored = [json.loads(line) for line in target.read_text().splitlines()]
    tool_results = [
        block
        for record in restored
        if isinstance(record["message"]["content"], list)
        for block in record["message"]["content"]
        if block["type"] == "tool_result"
    ]
    assert len(tool_results) == 1
    content = tool_results[0]["content"]
    assert content[:-1] == [{"type": "text", "text": "Error:"}, *text_blocks]
    assert content[-1]["type"] == "text"
    assert "omitted from history" in content[-1]["text"]
    assert payload[:64] not in target.read_text()
