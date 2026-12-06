"""E2E: a claude-sdk agent reads Word, Excel and PowerPoint files with ``sys_os_read``.

A real Claude CLI (via the Agent SDK) calls the runner's ``sys_os_read`` through
Omnigent's MCP server, scripted by the mock model. Each read returns document
text, and the tool rows show it when expanded.
"""

from __future__ import annotations

import json
import shutil
import tempfile
import uuid
from pathlib import Path

import httpx
import pytest
from playwright.sync_api import Page, expect

from tests._helpers.operator_agents import post_operator_session
from tests._helpers.session import bind_session_runner
from tests.e2e_ui._claude_sdk_session import build_claude_sdk_bundle
from tests.e2e_ui.chat._claude_sdk_continuation import (
    ClaudeSdkRun,
    send_and_wait,
)
from tests.e2e_ui.chat._claude_sdk_continuation import (
    claude_sdk_run as claude_sdk_run,
)
from tests.e2e_ui.conftest import configure_mock_llm
from tests.inner.test_os_env_office import (
    pptx_slide,
    word_paragraph,
    write_docx,
    write_pptx,
    write_xlsx,
)

_READ_TOOL = "mcp__omnigent__sys_os_read"
_REPLY = "Read the report, the totals sheet and slide two."
_VIEWPORT = {"width": 1280, "height": 900}


def _write_documents(workspace: Path) -> None:
    write_docx(
        workspace / "report.docx",
        word_paragraph("Quarterly report", "Heading1")
        + word_paragraph("Revenue grew in every region.")
        + "<w:tbl><w:tr><w:tc>"
        + word_paragraph("North")
        + "</w:tc><w:tc>"
        + word_paragraph("12")
        + "</w:tc></w:tr></w:tbl>",
    )
    totals = (
        '<row r="1"><c r="A1" t="inlineStr"><is><t>Closed</t></is></c>'
        '<c r="B1" t="inlineStr"><is><t>Amount</t></is></c></row>'
        '<row r="2"><c r="A2" s="1"><v>45658</v></c><c r="B2"><v>1250.5</v></c></row>'
    )
    write_xlsx(workspace / "data.xlsx", {"Notes": "", "Totals": totals})
    write_pptx(
        workspace / "deck.pptx",
        [pptx_slide("Welcome"), pptx_slide("Results", "Margins up 4%"), pptx_slide("Q&amp;A")],
        notes={2: "Mention the new region"},
    )


def _read(call_id: str, arguments: dict[str, object]) -> dict[str, object]:
    return {
        "tool_calls": [
            {"call_id": call_id, "name": _READ_TOOL, "arguments": json.dumps(arguments)}
        ]
    }


def _read_outputs(base_url: str, session_id: str) -> list[str]:
    items = httpx.get(f"{base_url}/v1/sessions/{session_id}/items", timeout=10.0).json()["data"]
    return [
        json.dumps(item.get("output"))
        for item in items
        if item.get("type") == "function_call_output"
    ]


@pytest.mark.timeout(600)
# A recording at full viewport size keeps the expanded results legible.
@pytest.mark.browser_context_args(viewport=_VIEWPORT, record_video_size=_VIEWPORT)
def test_claude_sdk_reads_word_excel_and_powerpoint_files(
    request: pytest.FixtureRequest,
    live_server: str,
    mock_llm_server_url: str,
    claude_sdk_run: ClaudeSdkRun,
) -> None:
    """Each document read returns its text, and the expanded rows show it."""
    if shutil.which("claude") is None:
        pytest.skip("needs the claude CLI")
    workspace = Path(tempfile.mkdtemp(prefix="omnigent-e2e-office-docs-"))
    try:
        _write_documents(workspace)
        # A trusted operator agent may root its os_env at an absolute workspace.
        bundle = build_claude_sdk_bundle(
            f"sdk-office-docs-{uuid.uuid4().hex[:8]}",
            mock_llm_server_url,
            os_env={"type": "caller_process", "cwd": str(workspace), "sandbox": {"type": "none"}},
        )
        created = post_operator_session(
            httpx.post, f"{live_server}/v1/sessions", bundle, timeout=30.0
        )
        created.raise_for_status()
        session_id = str(created.json()["session_id"])
        claude_sdk_run.created.append(session_id)
        bind_session_runner(
            httpx.patch, live_server, session_id, claude_sdk_run.runner_id, timeout=10.0
        )
        token = f"office-docs-{uuid.uuid4().hex[:6]}"
        # Only the session's main requests advertise the read tool, so CLI side
        # requests cannot drain the script.
        configure_mock_llm(
            mock_llm_server_url,
            [
                _read("read-report", {"path": "report.docx"}),
                _read("read-totals", {"path": "data.xlsx", "sheet": "Totals"}),
                _read("read-slide", {"path": "deck.pptx", "offset": 2, "limit": 1}),
                *[{"text": _REPLY}] * 4,
            ],
            key=token,
            match=token,
            required_tools=[_READ_TOOL],
        )

        page: Page = request.getfixturevalue("page")
        page.goto(f"{live_server}/c/{session_id}")
        send_and_wait(page, f"Read report.docx, data.xlsx and deck.pptx. {token}", _REPLY)

        outputs = _read_outputs(live_server, session_id)
        assert any("# Quarterly report" in out and "| North | 12 |" in out for out in outputs)
        assert any("2025-01-01" in out and "1250.5" in out for out in outputs), outputs
        assert any("slide 2 of 3" in out and "Mention the new region" in out for out in outputs)

        worked = page.get_by_test_id("turn-worked-fold")
        expect(worked).to_be_visible(timeout=30_000)
        worked.locator('[data-slot="collapsible-trigger"]').first.click()
        expected = {
            "report.docx": "Revenue grew in every region.",
            "data.xlsx": "2025-01-01",
            "deck.pptx": "Margins up 4%",
        }
        for filename, text in expected.items():
            row = page.locator('[data-slot="collapsible-trigger"]', has_text=filename).first
            if not row.is_visible():
                page.get_by_text("Read 3 files").first.click()
            expect(row).to_be_visible(timeout=15_000)
            row.click()
            expect(row.locator("xpath=..")).to_contain_text(text, timeout=15_000)
            # Bring the result on screen and hold it long enough to read in the recording.
            row.locator("xpath=..").get_by_text(text).first.scroll_into_view_if_needed()
            page.wait_for_timeout(1_500)
    finally:
        shutil.rmtree(workspace, ignore_errors=True)
