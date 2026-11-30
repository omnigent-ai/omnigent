"""Native ``/clear`` replacement sessions keep the cleared session's title and project."""

from __future__ import annotations

import httpx
import pytest

from omnigent.entities.conversation import USER_SESSION_TITLE_MAX_CHARS
from omnigent.native._native_supersession import (
    clear_replacement_create_body,
    unfiled_clear_replacement_body,
)


@pytest.mark.parametrize(
    ("title", "expected_title"),
    [
        ("x" * (USER_SESSION_TITLE_MAX_CHARS + 20), "x" * USER_SESSION_TITLE_MAX_CHARS),
        ("", None),
        (None, None),
    ],
)
def test_clear_replacement_title_fits_the_create_limit(
    title: str | None, expected_title: str | None
) -> None:
    body = clear_replacement_create_body({"title": title}, agent_id="ag", labels={})

    assert body.get("title") == expected_title
    assert "project_id" not in body
    assert "workspace" not in body


@pytest.mark.parametrize(
    ("status_code", "old_session", "retries"),
    [
        (404, {"project_id": "proj_alpha"}, True),
        (403, {"project_id": "proj_alpha"}, False),
        (500, {"project_id": "proj_alpha"}, False),
        (404, {}, False),
    ],
)
def test_clear_replacement_retries_unfiled_only_after_project_not_found(
    status_code: int, old_session: dict[str, object], retries: bool
) -> None:
    create_body = clear_replacement_create_body(
        {**old_session, "title": "Fix login flow"}, agent_id="ag", labels={"k": "v"}
    )

    retry_body = unfiled_clear_replacement_body(create_body, httpx.Response(status_code))

    if retries:
        assert retry_body == {"agent_id": "ag", "labels": {"k": "v"}, "title": "Fix login flow"}
    else:
        assert retry_body is None


@pytest.mark.parametrize("failure", ["unreachable", "server_error", "lost_acknowledgement"])
async def test_native_handoffs_survive_outage_and_bridge_restart(tmp_path, failure: str) -> None:
    import json

    from omnigent.native._native_supersession import (
        queue_native_supersession,
        retry_pending_supersessions,
    )

    queue_native_supersession(tmp_path, "old", "new")
    queue_native_supersession(tmp_path, "new", "newer")
    received = []

    def unavailable(request: httpx.Request) -> httpx.Response:
        if failure == "lost_acknowledgement":
            received.append(json.loads(request.content)["data"]["target_conversation_id"])
        if failure != "server_error":
            raise httpx.ConnectError("offline", request=request)
        return httpx.Response(503)

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(unavailable), base_url="http://test"
    ) as client:
        await retry_pending_supersessions(client, tmp_path)
    assert len(list((tmp_path / "pending-supersessions").glob("*.json"))) == 2

    def recovered(request: httpx.Request) -> httpx.Response:
        received.append(json.loads(request.content)["data"]["target_conversation_id"])
        return httpx.Response(202)

    # A fresh client and a fresh pass use only the state saved on disk.
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(recovered), base_url="http://test"
    ) as client:
        await retry_pending_supersessions(client, tmp_path)
        await retry_pending_supersessions(client, tmp_path)
    assert set(received) == {"new", "newer"}
    assert not list((tmp_path / "pending-supersessions").glob("*.json"))
