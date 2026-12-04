"""Tests for the ``a2ui_surface_mutation`` conversation item type."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from omnigent.entities.conversation import (
    NON_CONTENT_ITEM_TYPES,
    A2uiSurfaceMutationData,
    ConversationItem,
    parse_item_data,
)
from omnigent.server.schemas import SessionItem

_CATALOG = "urn:omnigent:a2ui:catalog:basic-subset:v1"
_EXAMPLE = {
    "instance_id": "9f1c" + "0" * 28,
    "surface_id": "booking",
    "revision": 1,
    "op_id": "call_abc",
    "owner_invocation_id": "inv_1",
    "producer": {"kind": "tool", "name": "my-agent"},
    "title": "Booking form",
    "catalog_id": _CATALOG,
    "interactive": True,
    "closed": False,
    "messages": [
        {"version": "1.0", "createSurface": {"surfaceId": "booking", "catalogId": _CATALOG}},
        {
            "version": "1.0",
            "updateDataModel": {"surfaceId": "booking", "path": "/note", "value": None},
        },
    ],
}


def test_parse_a2ui_surface_mutation() -> None:
    data = parse_item_data("a2ui_surface_mutation", _EXAMPLE)
    assert isinstance(data, A2uiSurfaceMutationData)
    assert data.producer.kind == "tool" and data.revision == 1


def test_a2ui_surface_mutation_is_non_content() -> None:
    assert "a2ui_surface_mutation" in NON_CONTENT_ITEM_TYPES


def test_revision_starts_at_one() -> None:
    with pytest.raises(ValidationError):
        A2uiSurfaceMutationData(**{**_EXAMPLE, "revision": 0})


def test_api_dict_round_trips_through_session_item() -> None:
    item = ConversationItem(
        id="item_1",
        type="a2ui_surface_mutation",
        status="completed",
        response_id="a2ui_x",
        created_at=1,
        data=parse_item_data("a2ui_surface_mutation", _EXAMPLE),
    )
    api = item.to_api_dict()
    assert api["type"] == "a2ui_surface_mutation"
    # A null data-model value deletes a key, so it must survive the API shape.
    assert api["messages"][1]["updateDataModel"]["value"] is None
    parsed = SessionItem.model_validate(api).root
    assert parsed.type == "a2ui_surface_mutation"
    assert parsed.model_dump(
        exclude={"type", "id", "response_id", "status", "created_at", "created_by"}
    ) == (A2uiSurfaceMutationData(**_EXAMPLE).model_dump())
