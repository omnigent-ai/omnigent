"""Opaque key formats and registry retention preserve their canonical boundaries."""

from __future__ import annotations

from collections.abc import Iterator

import pytest

from omnigent.factory.beta import kinds
from omnigent.factory.beta.acceptance import (
    DELIVERY_RETENTION_DAYS,
    FORWARDED_ITEMS_PER_HOUR,
    PROJECT_BACKLOG_LIMIT,
)
from omnigent.factory.beta.kinds import DocKind, EventStream, HeldBy, Scope
from omnigent.factory.beta.slack_reply import REPLIES_PER_HOUR


@pytest.fixture(autouse=True)
def _beta_registry() -> Iterator[None]:
    """The registry as shipped, without the test kinds this package's other tests add."""
    yield


def test_key_formats_combine_parts_and_alternatives() -> None:
    """Composite opaque keys preserve alternatives, canonical revisions and sortable days."""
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


def test_a_workspace_kind_needs_a_ttl() -> None:
    """Workspace documents cannot outlive all cleanup paths without an expiry."""
    scope, key = Scope.WORKSPACE, kinds.key_format(kinds.ID)
    with pytest.raises(ValueError, match="needs ttl_days"):
        DocKind(code=950, cap=1, key=key, scope=scope)
    assert DocKind(code=950, cap=1, key=key, scope=scope, ttl_days=30).ttl_days == 30


@pytest.mark.parametrize("ttl", [None, 0, -1, 31])
def test_user_kinds_always_need_a_ttl_of_at_most_30_days(ttl: int | None) -> None:
    """User-scoped kinds require a positive retention period of at most thirty days."""
    with pytest.raises(ValueError, match="ttl_days between 1 and 30"):
        DocKind(code=950, cap=1, key=kinds.key_format(kinds.ID), scope=Scope.USER, ttl_days=ttl)


def test_a_claim_is_workspace_wide_and_held_by_a_project_kind() -> None:
    """Claim registration requires a workspace scope and a project-scoped holder."""
    key, held_by = kinds.key_format(kinds.ID), HeldBy("holder", "target")
    with pytest.raises(ValueError, match="isn't workspace-wide"):
        DocKind(code=950, cap=1, key=key, held_by=held_by)
    claim = DocKind(code=950, cap=1, key=key, scope=Scope.WORKSPACE, ttl_days=30, held_by=held_by)
    with pytest.raises(ValueError, match="'holder' isn't a kind under a project"):
        kinds.check_doc_kinds({"claim": claim})
    with pytest.raises(ValueError, match="'holder' isn't a kind under a project"):
        kinds.check_doc_kinds(
            {
                "claim": claim,
                "holder": DocKind(
                    code=952, cap=1, key=key, scope=Scope.WORKSPACE, ttl_days=30, held_by=held_by
                ),
            }
        )
    kinds.check_doc_kinds({"claim": claim, "holder": DocKind(code=951, cap=1, key=key)})


def test_duplicate_kind_codes_are_refused() -> None:
    """Two kinds sharing a storage code would corrupt each other's documents."""
    key = kinds.key_format(kinds.ID)
    registry = {
        "first": DocKind(code=950, cap=1, key=key),
        "second": DocKind(code=950, cap=1, key=key),
    }
    with pytest.raises(ValueError, match="kind code 950 is shared by 'first' and 'second'"):
        kinds.check_doc_kinds(registry)
    # Codes below the feature minimum are the store's own.
    for code in (99, 0):
        with pytest.raises(ValueError, match=f"kind code {code} is reserved"):
            kinds.check_doc_kinds({"only": DocKind(code=code, cap=1, key=key)})


def test_duplicate_and_reserved_stream_codes_are_refused() -> None:
    """Streams sharing a code, or reusing a reserved one, would mix their events."""
    registry = {
        "first": EventStream(code=950, ttl_days=30),
        "second": EventStream(code=950, ttl_days=30),
    }
    with pytest.raises(ValueError, match="stream code 950 is shared by 'first' and 'second'"):
        kinds.check_event_streams(registry)
    # 101 is retired and codes below the feature minimum are the store's own.
    for code in (101, 99, 0):
        with pytest.raises(ValueError, match=f"stream code {code} is reserved"):
            kinds.check_event_streams({"only": EventStream(code=code, ttl_days=30)})
    kinds.check_event_streams({"only": EventStream(code=950, ttl_days=30)})


def test_receipt_and_reply_kinds_hold_the_most_their_hourly_limits_allow() -> None:
    """A full hour after hour must reach the limit's refusal, not its kind's cap. A document
    lives up to a day past its time to live, until the purge reaches it."""
    receipts = kinds.DOC_KINDS["pending_delivery"]
    terminal = FORWARDED_ITEMS_PER_HOUR * 24 * (DELIVERY_RETENTION_DAYS + 1)
    assert receipts.cap >= terminal + PROJECT_BACKLOG_LIMIT
    replies = kinds.DOC_KINDS["slack_msg"]
    assert replies.ttl_days is not None
    # Each reply keeps its record and one hourly marker.
    assert replies.cap >= 2 * REPLIES_PER_HOUR * 24 * (replies.ttl_days + 1)
