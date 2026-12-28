"""The Lead records a Home space suggestion that the owner's board offers and can hide."""

from pathlib import Path
from typing import Any

import pytest

from omnigent.runner.identity import ORCHESTRATION_SOURCE_HEADER
from omnigent.server.auth import LEVEL_MANAGE
from tests._helpers.space_seed import published_space, template_space
from tests.server.routes.test_factory_identity_sessions import (
    ALICE,
    HEADERS,
    _agent_in,
    client_for,  # noqa: F401
)
from tests.server.routes.test_factory_routes import AS_BOB, _share
from tests.server.test_factory_lead_home_space_set import (
    _call,
    _emitted_audit_rows,
    _lead_with_spaces,
    _linked,
    _space,
    _with_turn,
)

pytestmark = pytest.mark.asyncio

SUGGEST = "home_space_suggest"


async def _owner_view(client: Any, project: str) -> dict[str, Any]:
    response = await client.get(f"/v1/projects/{project}/factory", headers=HEADERS)
    assert response.status_code == 200, response.text
    return response.json()


async def _owner_patch(client: Any, project: str, **changes: Any) -> Any:
    return await client.patch(
        f"/v1/projects/{project}/factory/settings", headers=HEADERS, json=changes
    )


def _suggested(view: dict[str, Any]) -> tuple[object, object]:
    return view["home_space_suggestion_id"], view["home_space_suggestion_dismissed"]


async def test_the_lead_records_a_suggestion_without_an_owner_turn_and_the_call_is_audited(
    client_for: Any,  # noqa: F811
    db_uri: str,
    tmp_path: Path,
) -> None:
    client, project, lead, store = await _lead_with_spaces(client_for, db_uri, tmp_path)
    first, second = _space(store), _space(store, "rebuilt overview")
    assert _suggested(await _owner_view(client, project)) == (None, False)
    # Without a turn the owner opened, linking refuses and points at the suggestion.
    failed, message = await _call(client, lead, "home_space_set", parse_json=False, space_id=first)
    assert failed and "home_space_suggest" in message, message
    with _emitted_audit_rows() as rows:
        failed, result = await _call(client, lead, SUGGEST, space_id=first)
        assert not failed, result
        assert result == {
            "object": "project.home_space_suggestion",
            "home_space_suggestion_id": first,
            "previous_home_space_suggestion_id": None,
        }
        # A later suggestion replaces it and reports the one it replaced.
        failed, result = await _call(client, lead, SUGGEST, space_id=second)
        assert not failed, result
        assert result["previous_home_space_suggestion_id"] == first
    audited = [
        dict(row["attributes"]) for row in rows if row["attributes"].get("factory_tool") == SUGGEST
    ]
    assert [(a["space_id"], a["previous_space_id"]) for a in audited] == [
        (first, ""),
        (second, first),
    ]
    assert {a["source_session_id"] for a in audited} == {lead[ORCHESTRATION_SOURCE_HEADER]}
    assert _suggested(await _owner_view(client, project)) == (second, False)
    # Suggesting links nothing.
    assert _linked(client, project) is None


async def test_the_suggestion_refuses_spaces_that_are_not_the_owners_to_offer(
    client_for: Any,  # noqa: F811
    db_uri: str,
    tmp_path: Path,
) -> None:
    client, project, lead, store = await _lead_with_spaces(client_for, db_uri, tmp_path)
    someone_elses = published_space(store, "theirs", owner="bob@example.com")
    template = template_space(store, owner=ALICE)
    unpublished = store.create(ALICE, "draft").id
    for space_id in (someone_elses, template, unpublished, "missing-space"):
        failed, message = await _call(client, lead, SUGGEST, parse_json=False, space_id=space_id)
        assert failed and "No published Space of the owner's" in message, (space_id, message)
    # Another role's session can't suggest one either.
    other = _agent_in(db_uri, project)
    failed, message = await _call(client, other, SUGGEST, parse_json=False, space_id=_space(store))
    assert failed and "Only the project's Lead" in message, message
    assert _suggested(await _owner_view(client, project)) == (None, False)


async def test_linking_answers_the_suggestion_and_a_dismissal_holds_for_good(
    client_for: Any,  # noqa: F811
    db_uri: str,
    tmp_path: Path,
) -> None:
    client, project, lead, store = await _lead_with_spaces(client_for, db_uri, tmp_path)
    suggested = _space(store)
    failed, result = await _call(client, lead, SUGGEST, space_id=suggested)
    assert not failed, result
    # The owner links it from the board: the suggestion is answered, so it's cleared, and
    # unlinking later doesn't bring it back.
    linked = await _owner_patch(
        client, project, home_space_id=suggested, require_no_home_space=True
    )
    assert linked.status_code == 200, linked.text
    assert linked.json()["home_space_suggestion_id"] is None
    failed, message = await _call(
        client, lead, SUGGEST, parse_json=False, space_id=_space(store, "another")
    )
    assert failed and "already has a Home space" in message, message
    unlinked = await _owner_patch(
        client, project, home_space_id=None, expected_home_space_id=suggested
    )
    assert unlinked.status_code == 200, unlinked.text
    assert _suggested(unlinked.json()) == (None, False)

    # A new suggestion, then the owner hides it: no later suggestion is recorded.
    failed, result = await _call(client, lead, SUGGEST, space_id=suggested)
    assert not failed, result
    hidden = await _owner_patch(client, project, home_space_suggestion_dismissed=True)
    assert hidden.status_code == 200, hidden.text
    assert _suggested(hidden.json()) == (suggested, True)
    failed, message = await _call(
        client, lead, SUGGEST, parse_json=False, space_id=_space(store, "later")
    )
    assert failed and "The owner hid the Home space suggestion" in message, message
    assert _suggested(await _owner_view(client, project)) == (suggested, True)
    # Linking from the ⋯ menu still works once it's hidden.
    lead = await _with_turn(db_uri, lead)
    failed, result = await _call(client, lead, "home_space_set", space_id=suggested)
    assert not failed, result
    assert _linked(client, project) == suggested


async def test_only_the_owner_hides_the_suggestion_and_only_with_true(
    client_for: Any,  # noqa: F811
    db_uri: str,
    tmp_path: Path,
) -> None:
    client, project, lead, store = await _lead_with_spaces(client_for, db_uri, tmp_path)
    suggested = _space(store)
    failed, result = await _call(client, lead, SUGGEST, space_id=suggested)
    assert not failed, result
    # A Manager can't hide the owner's suggestion.
    _share(db_uri, project, LEVEL_MANAGE)
    managed = await client.patch(
        f"/v1/projects/{project}/factory/settings",
        headers=AS_BOB,
        json={"home_space_suggestion_dismissed": True},
    )
    assert managed.status_code == 403, managed.text
    view = await client.get(f"/v1/projects/{project}/factory", headers=AS_BOB)
    assert view.status_code == 200, view.text
    assert not {"home_space_suggestion_id", "home_space_suggestion_dismissed"} & view.json().keys()
    assert _suggested(await _owner_view(client, project)) == (suggested, False)
    for value in (False, None):
        refused = await _owner_patch(client, project, home_space_suggestion_dismissed=value)
        assert refused.status_code == 400, (value, refused.text)
    hidden = await _owner_patch(client, project, home_space_suggestion_dismissed=True)
    assert hidden.status_code == 200, hidden.text
    # Null can't undo a dismissal either.
    undo = await _owner_patch(client, project, home_space_suggestion_dismissed=None)
    assert undo.status_code == 400, undo.text
    # Only the Lead records a suggestion; settings writes refuse it and unknown keys.
    for forbidden in ({"home_space_suggestion_id": suggested}, {"dismissed": True}):
        response = await _owner_patch(client, project, **forbidden)
        assert response.status_code == 422, (forbidden, response.text)
    assert _suggested(await _owner_view(client, project)) == (suggested, True)
