"""Guard completion verification across settings, activity, HTTP and observed PR facts."""

from typing import Any

import httpx
import pytest
import respx

from omnigent.factory.ticket_card_status import derived_ticket_phase
from omnigent.factory.ticket_store import EventActor
from tests.factory.test_ticket_journeys import FINAL
from tests.factory.test_ticket_journeys import board as board
from tests.factory.test_ticket_journeys import server as server
from tests.server.conftest import _first_party_origin_on_asgi as _first_party_origin_on_asgi
from tests.server.conftest import mock_llm as mock_llm
from tests.server.conftest import runtime_init as runtime_init
from tests.server.routes.test_factory_routes import AS_ALICE, _from_agent
from tests.server.test_project_access_provider import ALICE


@pytest.mark.parametrize(
    ("complete", "statuses", "phase"),
    [
        (False, [], None),
        (False, [{"availability": "unavailable"}], None),
        (False, [{"state": "OPEN", "is_draft": True}], "building"),
        (False, [{"state": "OPEN", "is_draft": False}], "review"),
        (False, [{"state": "OPEN", "is_draft": False, "merge_state_status": "CLEAN"}], "landing"),
        (False, [{"state": "MERGED"}, {"state": "CLOSED"}], "verifying"),
        (True, [], "complete"),
    ],
)
def test_observed_phases(
    complete: bool, statuses: list[dict[str, Any]], phase: str | None
) -> None:
    """Incomplete or unavailable provider data cannot invent a terminal state."""
    assert derived_ticket_phase(complete, statuses) == phase


@pytest.mark.asyncio
async def test_completion_gate_http_journey(board: Any, db_uri: str) -> None:
    """The live setting guards closure while leaving default-off edits unchanged."""
    call = board.request
    settings_url = f"/v1/projects/{board.project}/factory/settings"
    view_url = f"/v1/projects/{board.project}/factory"
    assert (await board.client.get(view_url, headers=AS_ALICE)).json()[
        "require_verification_to_close"
    ] is False
    ticket = "/" + (await call("POST", title="Default off"))["id"]
    await call("PATCH", ticket, stage_id="done")
    evidence_ticket = "/" + (await call("POST", title="Evidence"))["id"]
    for invalid in ("", "x" * 2001):
        await call("PATCH", evidence_ticket, verification_evidence=invalid, status=422)
    await call("PATCH", evidence_ticket, allow_open_asks="true", status=422)
    secret = "gh" + "p_" + "Example0123456789abcdef"
    await call(
        "PATCH",
        evidence_ticket,
        user=_from_agent(db_uri, ALICE),
        verification_evidence=f"Tested {secret}",
    )
    events = (await call("GET", evidence_ticket + "/events"))["data"]
    payload = events[-1]["payload"]
    assert secret not in str(payload) and payload["verification_evidence"].startswith("Tested ")
    assert payload["redacted"][0]["field"] == "verification_evidence"
    for bad in (1, "true"):
        assert (
            await board.client.patch(
                settings_url, headers=AS_ALICE, json={"require_verification_to_close": bad}
            )
        ).status_code == 422
    response = await board.client.patch(
        settings_url, headers=AS_ALICE, json={"require_verification_to_close": True}
    )
    assert response.status_code == 200, response.text
    for edit in ({}, {"verification_evidence": "  "}):
        await call("PATCH", evidence_ticket, stage_id="done", status=400, **edit)
    await call("PATCH", evidence_ticket, stage_id="done", verification_evidence="Tests passed")
    final_ticket = "/" + (await call("POST", title="Final"))["id"]
    await call("PATCH", final_ticket, stage_id="done", final=True, comment=FINAL)
    for bypass in (False, True):
        ask = "/" + (await call("POST", title="Ask", labels=[{"key": "needs-human"}]))["id"]
        await call("PATCH", ask, stage_id="done", verification_evidence="Checked", status=400)
        await call(
            "PATCH",
            ask,
            stage_id="done",
            verification_evidence="Checked",
            **({"allow_open_asks": True} if bypass else {"remove_labels": ["needs-human"]}),
        )
    board.factory.settings.update_stages(
        board.project,
        actor=EventActor(user_id=ALICE),
        moves={},
        document={
            "stages": [
                {"id": "open", "name": "Open"},
                {"id": "in_progress", "name": "Working"},
                {"id": "review", "name": "Review"},
                {"id": "done", "name": "Done", "is_complete": True, "outcome": "done"},
                {
                    "id": "cancelled",
                    "name": "Cancelled",
                    "is_complete": True,
                    "outcome": "cancelled",
                },
            ]
        },
    )
    cancelled = "/" + (await call("POST", title="Cancelled"))["id"]
    await call("PATCH", cancelled, stage_id="cancelled")


@pytest.mark.asyncio
async def test_pr_status_route_observes_provider(board: Any) -> None:
    """A merged PR drives the additive phase fields until the stage completes."""
    call = board.request
    ticket = "/" + (await call("POST", title="PR"))["id"]
    await call(
        "PATCH",
        ticket,
        outputs=[{"type": "pull_request", "url": "https://github.com/example/repo/pull/1"}],
    )
    with respx.mock(assert_all_called=False) as upstream:
        upstream.route().mock(
            return_value=httpx.Response(200, json={"state": "closed", "merged_at": "today"})
        )
        status = await call("GET", ticket + "/pull-requests/status")
        assert status["data"][0]["state"] == "MERGED"
        assert (status["phase"], status["needs_verification"]) == ("verifying", True)
        await call("PATCH", ticket, stage_id="done")
        status = await call("GET", ticket + "/pull-requests/status")
        assert (status["phase"], status["needs_verification"]) == ("complete", False)
