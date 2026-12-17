"""Snapshot serialization preserves meaning and refuses lossy or oversized input."""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

import pytest

from omnigent.factory.approval_state import (
    ApprovalState,
    StoredApprovalGrant,
    encode_approval_state,
    load_approval_state,
)
from omnigent.factory.ticket_store import public_event_payload


def test_snapshot_encoding_is_deterministic_and_preserves_input() -> None:
    payload = {"z": [None, True, 3, 1.25], "a": {"giver": "editor@example.test"}}
    expected = b'{"a":{"giver":"editor@example.test"},"z":[null,true,3,1.25]}'
    assert encode_approval_state(payload, max_bytes=len(expected)) == expected
    assert (
        encode_approval_state({"a": payload["a"], "z": payload["z"]}, max_bytes=len(expected))
        == expected
    )
    assert list(payload) == ["z", "a"]
    assert json.loads(expected) == payload


@pytest.mark.parametrize(
    "text,expected", [("ok", b'{"text":"ok"}'), ("é", b'{"text":"\xc3\xa9"}')]
)
def test_snapshot_budget_counts_utf8_bytes(text: str, expected: bytes) -> None:
    payload = {"text": text}
    assert encode_approval_state(payload, max_bytes=len(expected)) == expected
    with pytest.raises(ValueError, match="byte budget"):
        encode_approval_state(payload, max_bytes=len(expected) - 1)
    assert payload == {"text": text}


@pytest.mark.parametrize(
    "payload",
    [
        [],
        None,
        {1: "numeric key"},
        {"nested": [{False: "boolean key"}]},
        {"value": (1, 2)},
        {"value": {1, 2}},
        {"value": float("nan")},
        {"value": float("inf")},
        {"value": float("-inf")},
        {"value": "\ud800"},
    ],
)
def test_snapshot_refuses_non_json_or_invalid_unicode(payload: Any) -> None:
    with pytest.raises(ValueError, match="Approval state"):
        encode_approval_state(payload, max_bytes=8_000)


def test_snapshot_refuses_cycles_without_mutating_input() -> None:
    payload: dict[str, Any] = {}
    payload["self"] = payload
    with pytest.raises(ValueError, match="valid UTF-8 JSON"):
        encode_approval_state(payload, max_bytes=8_000)
    assert payload["self"] is payload


@pytest.mark.parametrize("budget", [0, -1, True, 1.5, "8000", None])
def test_snapshot_requires_an_explicit_positive_integer_budget(budget: Any) -> None:
    with pytest.raises(ValueError, match="positive integer"):
        encode_approval_state({}, max_bytes=budget)


def test_material_and_target_generations_cannot_be_restored_by_content() -> None:
    state = load_approval_state(None, fingerprint="a" * 64)
    assert state.material_changed("a" * 64) is state
    restored = state.material_changed("b" * 64).material_changed("a" * 64)
    assert restored.context_generation == state.context_generation + 2
    assert restored.lineage == state.lineage
    first = restored.register_target("plan", "Plan", "revision-a")
    assert first.register_target("plan", "Plan", "revision-a") is first
    target = first.register_target("plan", "Plan", "revision-b").register_target(
        "plan", "Plan", "revision-a"
    )
    assert target.targets[0].generation == 3
    renamed = target.register_target("plan", "Renamed", "revision-a")
    assert renamed.targets[0].generation == 3
    assert renamed.context_generation == restored.context_generation
    event = SimpleNamespace(kind="approval_state", payload={"state": renamed.model_dump()})
    assert load_approval_state(event, fingerprint="a" * 64) == renamed


@pytest.mark.parametrize("payload", [{}, {"state": None}, {"state": {"format": 2}}])
def test_corrupt_existing_state_never_creates_a_fresh_lineage(payload: Any) -> None:
    with pytest.raises((ValueError, KeyError)):
        load_approval_state(
            SimpleNamespace(kind="approval_state", payload=payload), fingerprint="a" * 64
        )


def test_target_overflow_preserves_original_state() -> None:
    state = load_approval_state(None, fingerprint="a" * 64)
    for i in range(8):
        state = state.register_target(f"target-{i}", "Plan", "revision")
    with pytest.raises(ValueError):
        state.register_target("ninth", "Plan", "revision")
    assert len(state.targets) == 8
    with pytest.raises(ValueError):
        ApprovalState.model_validate({**state.model_dump(), "context_generation": True})


def test_public_activity_omits_private_grant_registration_lineage() -> None:
    payload = {
        "state": {"grants": [{"signer_lineage": "r123", "policy_lineage": "a" * 32}]},
        "operation": {"action": "approve", "actor": "editor@example.test", "private": "hidden"},
    }
    shown = public_event_payload(SimpleNamespace(kind="approval_state", payload=payload))
    assert shown == {"approval_action": {"action": "approve", "actor": "editor@example.test"}}
    assert payload["state"]["grants"][0]["signer_lineage"] == "r123"


def test_stored_grants_require_explicit_human_origin() -> None:
    payload = {
        "id": "a" * 32,
        "approval_id": "review",
        "signer_id": "editor@example.test",
        "signer_lineage": "r123",
        "policy_lineage": "b" * 32,
        "source_session_id": None,
        "origin_position": 1,
        "given_at": 100,
        "policy_revision": 1,
        "authority_generation": 1,
        "context_generation": 1,
        "lineage": "c" * 32,
    }
    assert StoredApprovalGrant.model_validate(payload).source_session_id is None
    for invalid in (
        {key: value for key, value in payload.items() if key != "source_session_id"},
        {**payload, "source_session_id": "d" * 32},
        {**payload, "policy_lineage": "unknown"},
    ):
        with pytest.raises(ValueError):
            StoredApprovalGrant.model_validate(invalid)
