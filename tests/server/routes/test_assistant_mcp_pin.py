"""A runner that cannot pin MCP servers is refused Otto's bundle; one that can gets it."""

from __future__ import annotations

from pathlib import Path
from pathlib import Path as _Path

from omnigent.automations_availability import ACCEPTED_TOOL_GROUPS_HEADER, MCP_PIN_HEADER
from omnigent.mcp_selection import MCP_SELECTION_HEADER
from omnigent.resources import assistant as assistant_resources
from omnigent.runner.identity import SESSION_CREDENTIALS_CAPABILITY_HEADER
from omnigent.server.app import _tar_gz_dir
from omnigent.server.bundles import bundle_pins_inherited_mcp
from tests.server.assistant_support import build_app, fake_session_create, person

_ALICE = "alice@example.com"
_BUNDLE = _Path(assistant_resources.__file__).parent / "bundle"


async def test_a_runner_without_the_pin_is_refused_otto_and_one_with_it_gets_the_bundle(
    db_uri: str, tmp_path: Path
) -> None:
    app = build_app(db_uri, tmp_path)
    fake_session_create(app, created=[])
    async with person(app, _ALICE) as alice:
        session_id = (await alice.get("/v1/assistant")).json()["session_id"]
        runner = {
            MCP_SELECTION_HEADER: "1",
            ACCEPTED_TOOL_GROUPS_HEADER: "assistant,spaces",
            SESSION_CREDENTIALS_CAPABILITY_HEADER: "1",
        }
        without_pin = await alice.get(f"/v1/sessions/{session_id}/agent/contents", headers=runner)
        with_pin = await alice.get(
            f"/v1/sessions/{session_id}/agent/contents",
            headers={**runner, MCP_PIN_HEADER: "1"},
        )

    assert without_pin.status_code == 409, without_pin.text
    assert "update Omnigent" in without_pin.text
    assert with_pin.status_code == 200, with_pin.text


def test_only_a_bundle_that_pins_inherited_mcp_is_detected() -> None:
    assert bundle_pins_inherited_mcp(_tar_gz_dir(_BUNDLE)) is True
    proactive = _Path(__file__).parents[3] / "omnigent" / "resources" / "proactive" / "bundle"
    assert bundle_pins_inherited_mcp(_tar_gz_dir(proactive)) is False
