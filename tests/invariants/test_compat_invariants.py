"""Compatibility and fail-closed contracts for persisted envelopes."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest
import zstandard
from pydantic import ValidationError

from omnigent.db import compression
from omnigent.db.db_models import SCHEDULED_TASK_POLICIES_MAX_SERIALIZED_BYTES, SqlScheduledTask
from omnigent.entities.conversation import parse_item_data
from omnigent.entities.scheduled_task import ScheduledTaskPolicy
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.preference_sync import MAX_RECORD_BYTES, PreferenceSnapshot
from omnigent.stores.conversation_store.overrides import (
    decode_session_overrides,
    encode_session_overrides,
)
from omnigent.stores.inbox_item_store.sqlalchemy_store import _answer, _to_entity
from omnigent.stores.preference_store.sqlalchemy_store import _decode
from omnigent.stores.scheduled_task_store import (
    decode_mcp_services,
    decode_task_policies,
    encode_mcp_services,
    encode_task_policies,
)
from omnigent.stores.workflow_store import WorkflowStore
from tests.invariants import store_seeds as seeds


def test_inbox_legacy_envelopes_and_required_content() -> None:
    assert _answer(None) == ("none", None, None)
    assert _answer({"future": 1}) == ("none", None, None)
    assert _answer({"reason": "answered", "action": 2, "text": "ok", "future": 1}) == (
        "answered",
        2,
        "ok",
    )
    content = {
        "kind": "followup",
        "title": "Title",
        "body_md": "Body",
        "links": [],
        "actions": [],
        "media": [],
        "primary_link": None,
        "topic": "topic",
        "future": 42,
    }
    row = SimpleNamespace(
        id=seeds.row_id(4, 1),
        user_id=seeds.OWNER,
        source_session_id=seeds.SOURCE_SESSION_ID,
        agent_id=seeds.AGENT_ID,
        content=content,
        resolution=None,
        dedupe_key=None,
        status=1,
        created_at=seeds.BASE_TIME,
        resolved_at=None,
        expires_at=None,
    )
    item = _to_entity(row)
    assert (item.title, item.resolution) == ("Title", "none")
    for key in ("kind", "title", "body_md", "links", "actions", "media", "primary_link", "topic"):
        row.content = {name: value for name, value in content.items() if name != key}
        with pytest.raises(KeyError, match=key):
            _to_entity(row)


def test_scheduled_task_codecs_rollback_and_bounds() -> None:
    for raw in (None, "", "[]"):
        assert decode_mcp_services(raw) == ()
        assert decode_task_policies(raw) == ()
    assert encode_mcp_services(()) is None
    assert encode_task_policies(()) is None
    assert decode_mcp_services('["tools", "other"]') == ("tools", "other")
    policy = decode_task_policies('[{"name":"read","handler":"pkg.handler","future":42}]')
    assert policy == (ScheduledTaskPolicy(name="read", handler="pkg.handler"),)
    first = ScheduledTaskPolicy("read", "pkg.handler", {"z": 1, "a": 2})
    second = ScheduledTaskPolicy("read", "pkg.handler", {"a": 2, "z": 1})
    assert encode_task_policies((first,)) == encode_task_policies((second,))
    assert decode_task_policies(encode_task_policies((first,))) == (first,)
    for raw in ('[{"handler":"pkg.handler"}]', '[{"name":"read"}]'):
        with pytest.raises(KeyError):
            decode_task_policies(raw)
    for decode in (decode_mcp_services, decode_task_policies):
        with pytest.raises(json.JSONDecodeError):
            decode("[{")
    with pytest.raises(OmnigentError) as too_many:
        encode_mcp_services(("x" * 5000,))
    assert too_many.value.code == ErrorCode.INVALID_INPUT
    with pytest.raises(OmnigentError) as too_large:
        encode_task_policies(
            (ScheduledTaskPolicy("read", "pkg.handler", {"text": "x" * 1_000_000}),)
        )
    assert too_large.value.code == ErrorCode.INVALID_INPUT
    policy_column = SqlScheduledTask.__table__.c.policies.type
    oversized = compression.encode("x" * (SCHEDULED_TASK_POLICIES_MAX_SERIALIZED_BYTES + 1))
    with pytest.raises(ValueError, match="size limit"):
        policy_column.process_result_value(oversized, None)
    with pytest.raises(zstandard.ZstdError):
        policy_column.process_result_value(b"\x00\x01broken", None)


def test_conversation_old_records_and_unknown_values() -> None:
    decoded = decode_session_overrides('{"model_override":"example", "future":"lost"}')
    assert decoded["model_override"] == "example"
    assert decoded["reasoning_effort"] is None
    assert "future" not in decoded
    assert "future" not in json.loads(encode_session_overrides(decoded))
    assert all(value is None for value in decode_session_overrides(None).values())
    message = parse_item_data("message", {"role": "user", "content": []})
    assert message.is_meta is False and message.phase is None
    with pytest.raises(ValueError, match="unknown item type"):
        parse_item_data("future_item", {})


def test_workflow_legacy_plan_and_corruption(db_uri: str) -> None:
    store = WorkflowStore(db_uri)
    row = SimpleNamespace(
        id=seeds.row_id(10, 1),
        user_id=seeds.OWNER,
        name="example",
        description="description",
        created_at=seeds.BASE_TIME,
        updated_at=seeds.BASE_TIME,
        planning_session_id=None,
        plan='{"steps":[{"id":"one"}],"future":42}',
    )
    workflow = store._workflows([row])[0]
    assert workflow.steps == [{"id": "one"}]
    assert workflow.description_source is None
    row.plan = '{"steps":['
    with pytest.raises(json.JSONDecodeError):
        store._workflows([row])
    row.plan = '{"description_source":"example"}'
    with pytest.raises(KeyError, match="steps"):
        store._workflows([row])


def test_preference_protocol_and_bounded_decode(db_uri: str) -> None:
    store = seeds.preference_store(db_uri)
    snapshot = PreferenceSnapshot(identity=store.identity(seeds.OWNER))
    payload = snapshot.model_dump(mode="json")
    for bad in (
        {**payload, "protocol_version": 2},
        {**payload, "future": 1},
        {**payload, "identity": {**payload["identity"], "future": 1}},
    ):
        with pytest.raises(ValidationError):
            PreferenceSnapshot.model_validate(bad)
    mutation = seeds._plugin_mutation(store, "plugin", True)
    for version in (2, True, "1"):
        with pytest.raises(ValidationError):
            mutation.model_validate({**mutation.model_dump(), "protocol_version": version})
    with pytest.raises(ValueError):
        _decode(b"\x00", PreferenceSnapshot)
    with pytest.raises(zstandard.ZstdError):
        _decode(b"\x00\x01broken", PreferenceSnapshot)
    oversized = compression.encode("x" * (MAX_RECORD_BYTES + 1))
    assert oversized is not None
    with pytest.raises(ValueError, match="size limit"):
        _decode(oversized, PreferenceSnapshot)
    with pytest.raises(ValidationError):
        _decode('{"protocol_version":2}', PreferenceSnapshot)


def test_preference_pages_bind_revision_and_identity(db_uri: str) -> None:
    store = seeds.preference_store(db_uri)
    expected = seeds.add_preferences(store, 6, conflicts=2)
    keys = []
    cursor = None
    while True:
        page = store.read(user_id=seeds.OWNER, limit=3, cursor=cursor)
        keys.extend(seeds.preference_page_keys(page))
        cursor = page.next_cursor
        if cursor is None:
            break
    assert len(keys) == len(set(keys)) == len(expected)
    assert set(keys) == set(expected)

    cursor = store.read(user_id=seeds.OWNER, limit=2).next_cursor
    assert cursor is not None
    with pytest.raises(OmnigentError) as wrong_identity:
        store.read(user_id=seeds.OTHER_OWNER, limit=2, cursor=cursor)
    assert wrong_identity.value.code == ErrorCode.INVALID_INPUT
    store.apply(seeds._plugin_mutation(store, "additional", True), user_id=seeds.OWNER)
    with pytest.raises(OmnigentError) as stale:
        store.read(user_id=seeds.OWNER, limit=2, cursor=cursor)
    assert stale.value.code == ErrorCode.CONFLICT
