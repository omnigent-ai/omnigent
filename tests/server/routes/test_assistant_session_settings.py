"""Otto's model and effort, changed from its composer the way any session's are.

The owner's change applies to Otto's one session. Otto stays the owner's, keeps its harness
and binding, and still speaks only through a runner that holds its credential.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from omnigent.runner.identity import (
    ORCHESTRATION_SOURCE_HEADER,
    RUNNER_TUNNEL_TOKEN_HEADER,
    SESSION_CREDENTIAL_HEADER,
)
from tests.server.assistant_support import bind_runner, build_app, fake_session_create, person

ALICE = "alice@example.com"
BOB = "bob@example.com"
RUNNER_TOKEN = "otto-settings-runner-token"
CHANGE = {"model_override": "claude-opus-4-1", "reasoning_effort": "high"}


def _settings(snapshot: dict[str, Any]) -> dict[str, Any]:
    return {key: snapshot.get(key) for key in ("model_override", "reasoning_effort", "harness")}


async def test_the_owner_changes_ottos_model_and_effort_and_it_stays_otto(
    runtime_init: None, db_uri: str, tmp_path: Path
) -> None:
    app = build_app(db_uri, tmp_path)
    fake_session_create(app, created=[])
    async with person(app, ALICE) as alice:
        otto = (await alice.get("/v1/assistant")).json()["session_id"]

        changed = await alice.patch(f"/v1/sessions/{otto}", json=CHANGE)
        snapshot = (await alice.get(f"/v1/sessions/{otto}")).json()
        status = (await alice.get("/v1/assistant?provision=false")).json()

    assert changed.status_code == 200, changed.text
    assert _settings(snapshot) == {**CHANGE, "harness": "claude-sdk"}
    assert snapshot["labels"]["omnigent.assistant"] == ALICE
    assert status["session_id"] == otto


async def test_no_one_else_can_change_or_see_ottos_settings(
    runtime_init: None, db_uri: str, tmp_path: Path
) -> None:
    app = build_app(db_uri, tmp_path)
    fake_session_create(app, created=[])
    async with person(app, ALICE) as alice, person(app, BOB) as bob:
        otto = (await alice.get("/v1/assistant")).json()["session_id"]

        refused = await bob.patch(f"/v1/sessions/{otto}", json=CHANGE)
        unseen = await bob.get(f"/v1/sessions/{otto}")
        snapshot = (await alice.get(f"/v1/sessions/{otto}")).json()

    assert refused.status_code == 404, refused.text
    assert unseen.status_code == 404, unseen.text
    assert snapshot["model_override"] is None


async def test_after_a_change_otto_still_speaks_only_with_its_credential(
    runtime_init: None, db_uri: str, tmp_path: Path
) -> None:
    app = build_app(db_uri, tmp_path)
    fake_session_create(app, created=[])
    async with person(app, ALICE) as alice:
        otto = (await alice.get("/v1/assistant")).json()["session_id"]
        credential = bind_runner(app.state.test_conversations, otto, RUNNER_TOKEN)
        changed = await alice.patch(f"/v1/sessions/{otto}", json=CHANGE)
        assert changed.status_code == 200, changed.text
        runner = {ORCHESTRATION_SOURCE_HEADER: otto, RUNNER_TUNNEL_TOKEN_HEADER: RUNNER_TOKEN}

        told = await alice.post(
            "/v1/assistant/agent/tell",
            json={"text": "Switched models."},
            headers={**runner, SESSION_CREDENTIAL_HEADER: credential},
        )
        without_credential = await alice.post(
            "/v1/assistant/agent/tell", json={"text": "Switched models."}, headers=runner
        )

    assert told.status_code == 200, told.text
    assert without_credential.status_code == 403, without_credential.text
