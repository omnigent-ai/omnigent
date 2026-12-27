"""E2E: an OpenCode v2 question form round-trips through the web form."""

from __future__ import annotations

import asyncio
import contextlib
import threading
from typing import Any

import httpx
import pytest
from playwright.sync_api import Page, expect

from omnigent.harnesses.opencode_native.client import OpenCodeEvent
from omnigent.harnesses.opencode_native.forwarder import OpenCodeNativeForwarder

_FORM = '[data-testid="ask-user-question-form"]'
_SUBMIT = '[data-testid="ask-user-question-submit"]'


class _RecordingOpenCodeClient:
    """Record the form answer returned by the live web elicitation flow."""

    def __init__(self) -> None:
        self.replies: list[tuple[str, str, dict[str, Any]]] = []

    async def reply_form(self, session_id: str, form_id: str, answer: dict[str, Any]) -> bool:
        self.replies.append((session_id, form_id, answer))
        return True

    async def cancel_form(self, session_id: str, form_id: str) -> bool:
        return True


@pytest.mark.timeout(90)
def test_opencode_question_round_trips_through_web(
    page: Page,
    seeded_session: tuple[str, str],
) -> None:
    """form.created (multiselect) -> web checkboxes -> reply_form option values.

    The blank-label option is one OpenCode's question tool accepts; the card shows it
    under its description and the reply carries its original value.
    """
    base_url, session_id = seeded_session
    opencode = _RecordingOpenCodeClient()
    result: dict[str, object] = {}

    async def _forward_question() -> None:
        async with httpx.AsyncClient(base_url=base_url, timeout=60.0) as server:
            forwarder = OpenCodeNativeForwarder(
                session_id=session_id,
                opencode_session_id="ses_e2e",
                opencode_client=opencode,  # type: ignore[arg-type]
                server_client=server,
            )
            await forwarder.handle_event(
                OpenCodeEvent(
                    id=None,
                    type="form.created",
                    data={
                        "form": {
                            "id": "frm_e2e",
                            "sessionID": "ses_e2e",
                            "title": "Choose tools",
                            "metadata": {"kind": "question"},
                            "fields": [
                                {
                                    "key": "q0",
                                    "type": "multiselect",
                                    "title": "Choose tools",
                                    "description": "Which tools should run?",
                                    "options": [
                                        {"value": "Tests", "label": "Tests"},
                                        {"value": "Lint", "label": "Lint"},
                                        {"value": "Build", "label": "Build"},
                                        {"value": "", "label": "", "description": "Format"},
                                    ],
                                    "custom": True,
                                }
                            ],
                        }
                    },
                    location=None,
                )
            )
            task = forwarder._form_tasks["frm_e2e"]
            await task

    def _run_forwarder() -> None:
        try:
            asyncio.run(_forward_question())
        except Exception as exc:
            result["error"] = exc

    thread = threading.Thread(target=_run_forwarder, daemon=True)
    thread.start()
    try:
        page.goto(f"{base_url}/c/{session_id}")

        form = page.locator(_FORM)
        expect(form).to_be_visible(timeout=15_000)
        form.get_by_role("checkbox", name="Tests").check()
        form.get_by_role("checkbox", name="Lint").check()
        form.get_by_role("checkbox", name="Format").check()
        form.locator(_SUBMIT).click()
    finally:
        thread.join(timeout=5)
        if thread.is_alive():
            with contextlib.suppress(httpx.HTTPError):
                httpx.post(
                    f"{base_url}/v1/sessions/{session_id}/events",
                    json={
                        "type": "approval",
                        "data": {"elicitation_id": "frm_e2e", "action": "decline"},
                    },
                    timeout=10.0,
                ).raise_for_status()
            thread.join(timeout=30)

    assert not thread.is_alive(), "OpenCode form hook did not receive the web verdict"
    if "error" in result:
        raise AssertionError(f"forwarder failed: {result['error']}") from result["error"]
    assert opencode.replies == [("ses_e2e", "frm_e2e", {"q0": ["Tests", "Lint", ""]})]
