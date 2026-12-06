"""The beta registry: every stored code, its limits and key format, frozen."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import fields
from enum import Enum
from typing import Any

import pytest

from omnigent.db.beta_factory_models import BETA_FACTORY_DOC_KEY_MAX_BYTES
from omnigent.factory.beta import kinds
from omnigent.factory.beta.kinds import DocKind, HeldBy, KeyFormat, Scope

# Stored codes are imported by name and never change. Adding an entry adds a line
# here; changing a limit edits its line on purpose; a code never changes.
# Fields: code, cap, key, scope, writes_per_second, burst, ttl_days.
DOC_KINDS = {
    "kpi_rev": (100, 1000, "revision", "project", 2.0, 20, None, 50000),
    "role_kpi_rev": (101, 5000, "id:revision", "project", 2.0, 20, None, 50000),
    "stage_moves": (102, 20000, "id:revision", "project", 2.0, 20, None, 50000),
    "merged_prs": (103, 4000, "id:hash", "project", 100, 200, None, 40000),
    "line_stats": (104, 5000, "git_sha", "project", 2.0, 20, None, 50000),
    "slack_binding": (105, 50, "id", "project", 2.0, 20, None, 50000),
    "slack_thread": (106, 10000, "id:slack_ts", "project", 2.0, 20, 30, 50000),
    "slack_msg": (
        107,
        30000,
        "'r':reply_id | hour:slack_id:slack_ts:reply_id",
        "project",
        2.0,
        20,
        30,
        50000,
    ),
    "mandate_proposal": (108, 50, "id", "project", 2.0, 20, None, 50000),
    "memory": (110, 1000, "hash", "project", 2.0, 20, None, 50000),
    "cost_day": (111, 20000, "day:session_id", "project", 2.0, 20, 400, 50000),
    "kpi_head": (112, 50, "'project' | id", "project", 2.0, 20, None, 50000),
    "merged_prs_refresh": (113, 1, "'refresh'", "project", 2.0, 20, None, 50000),
    "slack_channel": (114, 10000, "slack_id", "workspace", 2.0, 20, 30, 50000),
    "board_read_window": (115, 500, "id", "project", 2.0, 20, 2, 50000),
    "ticket_intake_window": (116, 500, "id", "project", 2.0, 20, 2, 50000),
    "spend_attribution": (
        117,
        20000,
        "id:'r':id | id:'r':'orchestrator' | id:'t':id | id:'a':session_id:day:id | "
        "id:'l':session_id:id | id:'a':'i':id:day:id | id:'l':'i':id:id | "
        "id:'c':id | id:'s':day:session_id",
        "project",
        100,
        200,
        None,
        40000,
    ),
    "spend_attribution_head": (118, 3, "days", "project", 100, 200, None, 40000),
    "merged_prs_cursor": (120, 2000, "hash", "project", 10, 50, 1, 50000),
    "merged_prs_staging": (119, 2000, "id:id:hash", "project", 100, 200, None, 40000),
}
# Each workspace-wide claim, and the project document field that holds it.
HELD_BY = {"slack_channel": "slack_binding.channel_id"}
# A document code that a later change brings back with its kind, so no other kind
# may take it.
RESERVED_DOC_CODES = {109: "attention"}
# Fields: code, ttl_days, day_cap, rows_per_second, burst.
EVENT_STREAMS = {
    "usage": (100, 30, 50000, 5.0, 50),
    "slack_audit": (102, 90, 50000, 5.0, 50),
    "board_reads": (103, 30, 50000, 5.0, 50),
    "ticket_intakes": (104, 30, 50000, 5.0, 50),
}
# Stream codes of removed streams, so no other stream may take them.
RESERVED_STREAM_CODES = {101: "cost"}

FREE_TEXT_KEYS = ("Q4 revenue goal", "https://example.com/pr/1", "docs/plan.md", "")


@pytest.fixture(autouse=True)
def _beta_registry() -> Iterator[None]:
    """The registry as shipped, without the test kinds this package's other tests add."""
    yield


def _plain(value: Any) -> Any:
    if isinstance(value, Enum):
        return value.value
    return str(value) if isinstance(value, KeyFormat) else value


def _snapshot(registry: dict[str, Any]) -> dict[str, tuple[Any, ...]]:
    return {
        name: tuple(
            _plain(getattr(entry, field.name))
            for field in fields(entry)
            if field.name != "held_by"
        )
        for name, entry in registry.items()
    }


def test_every_stored_code_and_limit_is_frozen() -> None:
    assert _snapshot(kinds.DOC_KINDS) == DOC_KINDS
    held = {name: str(kind.held_by) for name, kind in kinds.DOC_KINDS.items() if kind.held_by}
    assert held == HELD_BY
    assert _snapshot(kinds.EVENT_STREAMS) == EVENT_STREAMS


def test_codes_are_unique_per_table_and_clear_of_the_store_s_own() -> None:
    for registry in (kinds.DOC_KINDS, kinds.EVENT_STREAMS):
        codes = [entry.code for entry in registry.values()]
        assert len(set(codes)) == len(codes)
        assert min(codes) >= kinds.FEATURE_CODE_MIN
    reserved = {kinds.COUNTER_KIND_CODE, kinds.DEAD_LETTER_KIND_CODE, kinds.LEASE_QUEUE_CODE}
    assert max(reserved) < kinds.FEATURE_CODE_MIN
    assert not {kind.code for kind in kinds.DOC_KINDS.values()} & RESERVED_DOC_CODES.keys()
    assert not {stream.code for stream in kinds.EVENT_STREAMS.values()} & (
        RESERVED_STREAM_CODES.keys()
    )


@pytest.mark.parametrize("name", list(kinds.DOC_KINDS))
def test_every_kind_takes_only_opaque_keys(name: str) -> None:
    key = kinds.DOC_KINDS[name].key
    example = key.example()
    assert key.matches(example) and len(example.encode()) <= BETA_FACTORY_DOC_KEY_MAX_BYTES
    assert not any(key.matches(text) for text in FREE_TEXT_KEYS)
    assert not key.matches(f"{example}\n") and not key.matches(f"{example}:extra")


def test_key_formats_combine_parts_and_alternatives() -> None:
    pair = kinds.key_format(kinds.ID, kinds.REVISION)
    assert pair.matches(f"{kinds.ID.example}:12") and not pair.matches("12")
    assert not pair.matches(f"{kinds.ID.example}:012")
    head = kinds.one_of(kinds.key_format(kinds.literal("project")), kinds.key_format(kinds.ID))
    assert head.matches("project") and head.matches(kinds.ID.example)
    assert not head.matches("project:x") and str(head) == "'project' | id"
    # A session id's public form passes as a token, whatever system issued it.
    session = kinds.key_format(kinds.SESSION_ID)
    assert all(session.matches(sid) for sid in ("conv_0e5d2c9a", "8123456789012345678"))
    # A day always has six digits, so days of different lengths still sort in order.
    day = kinds.key_format(kinds.DAY, kinds.SESSION_ID)
    assert day.matches("009999:root") and day.matches("010000:root")
    assert not any(day.matches(key) for key in ("9999:root", "1234567:root", "020790"))


def test_spend_snapshot_keys_keep_roles_tickets_and_opaque_sessions_distinct() -> None:
    generation, ticket = "a" * 32, "b" * 32
    rows = kinds.DOC_KINDS["spend_attribution"].key
    for suffix in (
        f"r:{ticket}",
        "r:orchestrator",
        f"t:{ticket}",
        f"a:conv_opaque-root:020790:{ticket}",
        f"l:conv_opaque-root:{ticket}",
        f"a:{'s' * 53}:020790:{ticket}",
        f"l:{'s' * 60}:{ticket}",
        f"a:i:{'c' * 32}:020790:{ticket}",
        f"l:i:{'c' * 32}:{ticket}",
        f"c:{ticket}",
        f"s:020790:{'s' * 64}",
    ):
        key = f"{generation}:{suffix}"
        assert rows.matches(key)
        assert len(key.encode()) <= BETA_FACTORY_DOC_KEY_MAX_BYTES
    for suffix in (
        "t:orchestrator",
        "r:engineer",
        f"a:root:20790:{ticket}",
        f"l:docs/plan.md:{ticket}",
        f"a:{'s' * 54}:020790:{ticket}",
        f"l:{'s' * 61}:{ticket}",
        "s:020790:" + "s" * 65,
    ):
        assert not rows.matches(f"{generation}:{suffix}")
    windows = kinds.DOC_KINDS["spend_attribution_head"].key
    assert all(windows.matches(str(days)) for days in (1, 9, 10, 99, 100, 399, 400))
    assert not any(windows.matches(days) for days in ("0", "01", "401", "1000", "-1"))


def test_a_workspace_kind_needs_a_ttl() -> None:
    scope, key = Scope.WORKSPACE, kinds.key_format(kinds.ID)
    with pytest.raises(ValueError, match="needs ttl_days"):
        DocKind(code=950, cap=1, key=key, scope=scope)
    assert DocKind(code=950, cap=1, key=key, scope=scope, ttl_days=30).ttl_days == 30


def test_a_claim_is_workspace_wide_and_held_by_a_project_kind() -> None:
    key, held_by = kinds.key_format(kinds.ID), HeldBy("holder", "target")
    with pytest.raises(ValueError, match="isn't workspace-wide"):
        DocKind(code=950, cap=1, key=key, held_by=held_by)
    claim = DocKind(code=950, cap=1, key=key, scope=Scope.WORKSPACE, ttl_days=30, held_by=held_by)
    with pytest.raises(ValueError, match="'holder' isn't a kind under a project"):
        kinds.check_doc_kinds({"claim": claim})
    with pytest.raises(ValueError, match="'holder' isn't a kind under a project"):
        kinds.check_doc_kinds({"claim": claim, "holder": claim})
    kinds.check_doc_kinds({"claim": claim, "holder": DocKind(code=951, cap=1, key=key)})


@pytest.mark.parametrize("ttl", [None, 0, -1, 31, 400])
def test_user_kinds_always_need_a_ttl_of_at_most_30_days(ttl: int | None) -> None:
    with pytest.raises(ValueError, match="ttl_days between 1 and 30"):
        DocKind(code=950, cap=1, key=kinds.key_format(kinds.ID), scope=Scope.USER, ttl_days=ttl)


@pytest.mark.parametrize("ttl", [1, 15, 30])
def test_user_kinds_accept_a_ttl_within_30_days(ttl: int) -> None:
    assert (
        DocKind(
            code=950, cap=1, key=kinds.key_format(kinds.ID), scope=Scope.USER, ttl_days=ttl
        ).ttl_days
        == ttl
    )


def test_work_queues_are_removed_and_their_codes_stay_reserved() -> None:
    assert not hasattr(kinds, "QUEUES")
    assert not hasattr(kinds, "WorkQueue")
    assert frozenset({100}) == kinds.RESERVED_QUEUE_CODES
    assert kinds.LEASE_QUEUE_CODE == 0
    assert kinds.LEASE_QUEUE_CODE not in kinds.RESERVED_QUEUE_CODES
    assert kinds.DEAD_LETTER_KIND_CODE == 1
    assert all(kind.code != 1 for kind in kinds.DOC_KINDS.values())


def test_reply_keys_hold_only_an_hour_a_channel_a_thread_timestamp_and_a_reply_id() -> None:
    key = kinds.DOC_KINDS["slack_msg"].key
    assert key.matches("r:" + "a" * 64)
    assert key.matches("h0500000:C0123ABC:1700000000.000100:r-1")
    longest = f"h9999999:{'C' * 32}:{'9' * 12}.{'9' * 8}:{'a' * 64}"
    assert key.matches(longest)
    assert len(longest.encode()) == BETA_FACTORY_DOC_KEY_MAX_BYTES == 128
    for wrong in (
        "r:Reply",
        "r:" + "a" * 65,
        "r:a:b",
        "r:",
        "h500000:C0123ABC:1700000000.000100:r1",
        "h0500000:r1",
        "h0500000:C0123ABC:1700000000.000100:",
        "h:0500000:C0123ABC:1700000000.000100:r1",
        "h0500000:1700000000.000100:r1",
        f"h0500000:{'C' * 33}:1700000000.000100:r1",
        "h0500000:channel:1700000000.000100:r1",
        "h0500000:C0123ABC:1700000000:r1",
        f"h0500000:C0123ABC:{'9' * 13}.000100:r1",
        f"h0500000:C0123ABC:1700000000.{'9' * 9}:r1",
        "h0500000:C0123ABC:1700000000.000100:" + "a" * 65,
        "x:r1",
    ):
        assert not key.matches(wrong), wrong
