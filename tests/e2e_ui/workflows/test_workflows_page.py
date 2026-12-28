"""Workflow menu actions through the built SPA and real server."""

from uuid import uuid4

import httpx
import pytest
from playwright.sync_api import Page, expect

from tests._helpers.polling import poll_until
from tests.e2e_ui.conftest import configure_mock_llm

pytestmark = pytest.mark.min_server_version("0.23.0")


@pytest.mark.parametrize("draft", [False, True], ids=["saved-plan", "draft"])
def test_clone_workflow(page: Page, seeded_session: tuple[str, str], draft: bool) -> None:
    """Clone persists an independent plan and opens it without the source's chat."""
    base_url, planning_session_id = seeded_session
    name = f"Review changes {uuid4().hex[:8]}"
    description = "Review open changes and write a summary."
    steps = (
        []
        if draft
        else [
            {"id": "review", "name": "Review changes", "goal": "Find bugs", "depends_on": []},
            {
                "id": "summarize",
                "name": "Write summary",
                "goal": "Summarize findings",
                "depends_on": ["review"],
            },
        ]
    )
    workflow_ids: list[str] = []
    with httpx.Client(base_url=base_url, timeout=10.0) as client:
        try:
            response = client.post(
                "/v1/workflows", json={"name": name, "description": description, "steps": steps}
            )
            response.raise_for_status()
            source_id = response.json()["id"]
            workflow_ids.append(source_id)
            response = client.patch(
                f"/v1/workflows/{source_id}", json={"planning_session_id": planning_session_id}
            )
            response.raise_for_status()
            source = response.json()

            page.goto(f"{base_url}/workflows")
            page.get_by_role("button", name=f"Actions for {name}", exact=True).click()
            with page.expect_response(
                lambda response: (
                    response.url == f"{base_url}/v1/workflows"
                    and response.request.method == "POST"
                )
            ) as created:
                page.get_by_role("menuitem", name="Clone", exact=True).click()
            assert created.value.ok, created.value.text()
            copy = created.value.json()
            workflow_ids.append(copy["id"])
            assert copy["id"] != source_id
            assert copy["name"] == f"{name} (copy)"
            assert copy["description"] == source["description"]
            assert copy["steps"] == source["steps"]
            assert copy["is_draft"] is draft
            assert copy["planning_session_id"] is None

            expect(page).to_have_url(f"{base_url}/workflows/{copy['id']}")
            page.reload()
            expect(page.get_by_test_id("workflow-detail-title")).to_have_text(copy["name"])
            expect(page.get_by_text(description, exact=True)).to_be_visible()
            if draft:
                expect(page.get_by_text("No plan yet", exact=True)).to_be_visible()
                expect(page.get_by_test_id("workflow-detail-run")).to_be_disabled()
            else:
                expect(page.get_by_test_id("workflow-step-node")).to_have_count(2)
                expect(page.get_by_test_id("workflow-detail-run")).to_be_enabled()
                expect(page.get_by_test_id("workflow-runs-empty")).to_be_visible()

            page.get_by_test_id("workflow-detail-back").click()
            expect(page.get_by_role("button", name=f"Open {name}", exact=True)).to_be_visible()
            expect(
                page.get_by_role("button", name=f"Open {copy['name']}", exact=True)
            ).to_be_visible()
            assert client.get(f"/v1/workflows/{source_id}").json() == source
            assert client.get(f"/v1/workflows/{copy['id']}").json() == copy
        finally:
            for workflow_id in workflow_ids:
                client.delete(f"/v1/workflows/{workflow_id}")


def test_planning_chat_queues_follow_ups_while_running(
    page: Page,
    seeded_session: tuple[str, str],
    mock_llm_server_url: str,
) -> None:
    """The workflow planner queues button/Enter sends and delivers them once, in order."""
    base_url, planning_session_id = seeded_session
    name = f"Release checklist {uuid4().hex[:8]}"
    messages = [
        "Plan a release checklist. planning-queue-a",
        "Include a rollback step. planning-queue-b",
        "Also notify the on-call engineer. planning-queue-c",
    ]
    replies = [
        "I will draft the release checklist.",
        "The checklist will include a rollback step.",
        "The checklist will also notify the on-call engineer.",
    ]
    gate = "workflow-planning-turn"
    for index, reply in enumerate(replies):
        configure_mock_llm(
            mock_llm_server_url,
            [{"text": reply, "block": index == 0, "gate": gate}],
            match=f"planning-queue-{chr(ord('a') + index)}",
        )
    page.add_init_script(
        "localStorage.setItem('omnigent:background-session-titles', 'off');"
        "localStorage.setItem('omnigent:always-steer', 'false');"
    )
    workflow_id = None
    with httpx.Client(base_url=base_url, timeout=10.0) as client:

        def received_messages() -> list[str]:
            response = client.get(
                f"/v1/sessions/{planning_session_id}/items",
                params={"limit": 100, "order": "asc"},
            )
            response.raise_for_status()
            return [
                "".join(part.get("text", "") for part in item.get("content", []))
                for item in response.json()["data"]
                if item.get("type") == "message" and item.get("role") == "user"
            ]

        try:
            page.goto(f"{base_url}/workflows")
            page.get_by_role("button", name="New workflow", exact=True).click()
            dialog = page.get_by_role("dialog", name="New workflow", exact=True)
            dialog.get_by_label("Name", exact=True).fill(name)
            dialog.get_by_label("What should it do?").fill("Plan a safe release checklist.")
            with page.expect_response(
                lambda response: (
                    response.url == f"{base_url}/v1/workflows"
                    and response.request.method == "POST"
                )
            ) as created:
                dialog.get_by_role("button", name="Create draft", exact=True).click()
            assert created.value.ok, created.value.text()
            workflow_id = created.value.json()["id"]
            expect(page).to_have_url(f"{base_url}/workflows/{workflow_id}")

            # Reuse the runner-bound fixture; only the model's first reply is held.
            response = client.patch(
                f"/v1/workflows/{workflow_id}",
                json={"planning_session_id": planning_session_id},
            )
            response.raise_for_status()
            page.reload()
            planner = page.get_by_test_id("workflow-planning-chat")
            composer = planner.get_by_test_id("side-chat-input")
            send = planner.get_by_role("button", name="Send message", exact=True)
            expect(composer).to_be_enabled(timeout=30_000)
            composer.fill(messages[0])
            send.click()
            poll_until(
                lambda: httpx.get(f"{mock_llm_server_url}/gate/pending", timeout=5.0).json()[
                    "pending"
                ]
            )
            expect(planner.get_by_role("button", name="Interrupt session")).to_be_visible()

            composer.fill(messages[1])
            expect(send).to_be_enabled()
            send.click()
            expect(composer).to_have_value("")
            composer.fill(messages[2])
            composer.press("Enter")
            expect(composer).to_have_value("")
            queue = planner.get_by_role("list", name="Queued messages")
            expect(queue.get_by_role("listitem")).to_have_text(messages[1:])
            assert received_messages() == messages[:1]

            httpx.post(
                f"{mock_llm_server_url}/gate/release", params={"gate": gate}, timeout=5.0
            ).raise_for_status()
            for message, reply in zip(messages, replies, strict=True):
                expect(
                    planner.locator('[data-testid="message-bubble"][data-role="user"]').filter(
                        has_text=message
                    )
                ).to_have_count(1, timeout=30_000)
                expect(planner.get_by_text(reply, exact=True)).to_be_visible(timeout=30_000)
            expect(queue).to_be_hidden()
            expect(planner.get_by_test_id("working-indicator")).to_have_count(0)
            assert received_messages() == messages
        finally:
            httpx.post(f"{mock_llm_server_url}/gate/release", params={"gate": gate}, timeout=5.0)
            if workflow_id is not None:
                client.delete(f"/v1/workflows/{workflow_id}")
