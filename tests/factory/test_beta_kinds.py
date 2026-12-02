"""The beta registry: every stored code, its limits and key format, frozen."""

from __future__ import annotations

import ast
from collections.abc import Iterator
from dataclasses import fields
from enum import Enum
from pathlib import Path
from typing import Any

import pytest

from omnigent.db.beta_factory_models import BETA_FACTORY_DOC_KEY_MAX_BYTES
from omnigent.factory.beta import kinds
from omnigent.factory.beta.kinds import DocKind, KeyFormat, OwnedBy, Scope

# Stored codes are imported by name and never change. Adding an entry adds a line
# here; changing a limit edits its line on purpose; a code never changes.
# Fields: code, cap, key, scope, writes_per_second, burst, ttl_days, owned_by.
DOC_KINDS = {
    "kpi_rev": (100, 1000, "revision", "project", 2.0, 20, None, None),
    "role_kpi_rev": (101, 5000, "id:revision", "project", 2.0, 20, None, None),
    "stage_moves": (102, 20000, "id:revision", "project", 2.0, 20, None, None),
    "merged_prs": (103, 2000, "hash", "project", 2.0, 20, None, None),
    "line_stats": (104, 5000, "git_sha", "project", 2.0, 20, None, None),
    "slack_binding": (105, 50, "id", "project", 2.0, 20, None, None),
    "slack_thread": (106, 10000, "id:slack_ts", "project", 2.0, 20, 30, None),
    "slack_msg": (107, 20000, "id:slack_ts", "project", 2.0, 20, 30, None),
    "mandate_proposal": (108, 50, "id", "project", 2.0, 20, None, None),
    "attention": (109, 500, "session_id", "user", 2.0, 20, 30, None),
    "memory": (110, 1000, "hash", "project", 2.0, 20, None, None),
    "cost_day": (111, 20000, "revision:session_id", "project", 2.0, 20, 400, None),
    "kpi_head": (112, 50, "'project' | id", "project", 2.0, 20, None, None),
    "merged_prs_refresh": (113, 1, "'refresh'", "project", 2.0, 20, None, None),
    "slack_channel": (
        114,
        10000,
        "slack_id",
        "workspace",
        2.0,
        20,
        None,
        "slack_binding.channel_id",
    ),
}
# Fields: code, ttl_days, day_cap, rows_per_second, burst.
EVENT_STREAMS = {
    "usage": (100, 30, 50000, 5.0, 50),
    "cost": (101, 30, 50000, 5.0, 50),
    "slack_audit": (102, 90, 50000, 5.0, 50),
}
# Fields: code, max_attempts, lease_seconds, backoff_seconds, writes_per_second, burst.
QUEUES = {"slack_out": (100, 5, 60, 30, 2.0, 20)}

FREE_TEXT_KEYS = ("Q4 revenue goal", "https://example.com/pr/1", "docs/plan.md", "")


@pytest.fixture(autouse=True)
def _beta_registry() -> Iterator[None]:
    """The registry as shipped, without the test kinds this package's other tests add."""
    yield


def _plain(value: Any) -> Any:
    if isinstance(value, Enum):
        return value.value
    return str(value) if isinstance(value, KeyFormat | OwnedBy) else value


def _snapshot(registry: dict[str, Any]) -> dict[str, tuple[Any, ...]]:
    return {
        name: tuple(_plain(getattr(entry, field.name)) for field in fields(entry))
        for name, entry in registry.items()
    }


def test_every_stored_code_and_limit_is_frozen() -> None:
    assert _snapshot(kinds.DOC_KINDS) == DOC_KINDS
    assert _snapshot(kinds.EVENT_STREAMS) == EVENT_STREAMS
    assert _snapshot(kinds.QUEUES) == QUEUES


def test_codes_are_unique_per_table_and_clear_of_the_store_s_own() -> None:
    for registry in (kinds.DOC_KINDS, kinds.EVENT_STREAMS, kinds.QUEUES):
        codes = [entry.code for entry in registry.values()]
        assert len(set(codes)) == len(codes)
        assert min(codes) >= kinds.FEATURE_CODE_MIN
    reserved = {kinds.COUNTER_KIND_CODE, kinds.DEAD_LETTER_KIND_CODE, kinds.LEASE_QUEUE_CODE}
    assert max(reserved) < kinds.FEATURE_CODE_MIN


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


def test_a_workspace_kind_needs_a_ttl_or_an_owner() -> None:
    scope = Scope.WORKSPACE
    key, owner = kinds.key_format(kinds.ID), OwnedBy("slack_binding", "channel_id")
    with pytest.raises(ValueError, match="needs ttl_days or owned_by"):
        DocKind(code=950, cap=1, key=key, scope=scope)
    assert DocKind(code=950, cap=1, key=key, scope=scope, ttl_days=30).ttl_days == 30
    assert DocKind(code=950, cap=1, key=key, scope=scope, owned_by=owner).owned_by == owner
    with pytest.raises(ValueError, match="no owner"):
        DocKind(code=950, cap=1, key=key, owned_by=owner)


@pytest.mark.parametrize("ttl", [None, 0, -1, 31, 400])
@pytest.mark.parametrize("owner", [None, OwnedBy("slack_binding", "channel_id")])
def test_user_kinds_always_need_a_ttl_of_at_most_30_days(
    ttl: int | None, owner: OwnedBy | None
) -> None:
    with pytest.raises(ValueError, match="ttl_days between 1 and 30"):
        DocKind(
            code=950,
            cap=1,
            key=kinds.key_format(kinds.ID),
            scope=Scope.USER,
            ttl_days=ttl,
            owned_by=owner,
        )


@pytest.mark.parametrize("ttl", [1, 15, 30])
def test_user_kinds_accept_a_ttl_within_30_days(ttl: int) -> None:
    assert (
        DocKind(
            code=950, cap=1, key=kinds.key_format(kinds.ID), scope=Scope.USER, ttl_days=ttl
        ).ttl_days
        == ttl
    )


def test_an_owner_must_be_a_registered_kind_under_a_project() -> None:
    channel = kinds.DOC_KINDS["slack_channel"]
    # A TTL would release a live binding's claim, so the channel goes with its binding.
    assert channel.ttl_days is None and channel.owned_by == OwnedBy("slack_binding", "channel_id")
    kinds.check_doc_kinds(kinds.DOC_KINDS)
    binding = kinds.DOC_KINDS["slack_binding"]
    stray = DocKind(code=950, cap=1, key=binding.key, scope=Scope.USER, ttl_days=30)
    for registry in (
        {"slack_channel": channel},
        {"slack_channel": channel, "slack_binding": stray},
    ):
        with pytest.raises(ValueError, match="slack_channel's owner"):
            kinds.check_doc_kinds(registry)
    # The registry runs the check when it's built, at import.
    module = ast.parse(Path(kinds.__file__).read_text(encoding="utf-8"))
    assert any(
        isinstance(node, ast.Expr)
        and isinstance(node.value, ast.Call)
        and ast.unparse(node.value) == "check_doc_kinds(DOC_KINDS)"
        for node in module.body
    )
