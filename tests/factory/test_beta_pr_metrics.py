"""Line-stat inputs and cursor lifecycles preserve their storage boundaries."""

from __future__ import annotations

import uuid
from dataclasses import replace
from typing import Any

import pytest
from pydantic import ValidationError

from omnigent.factory.beta import kinds, pr_metrics
from omnigent.factory.beta.pr_metrics import (
    RecordLineStats,
)
from omnigent.factory.beta.store import (
    BetaCapError,
    SqlAlchemyBetaFactoryStore,
)
from tests.factory._beta_helpers import (
    COUNTS,
    FakeClock,
    _docs,
)

SHA = "a" * 40


@pytest.mark.parametrize(
    "arguments",
    [
        {"stats": [{**COUNTS, "sha": "a" * 39}]},
        {"stats": [{**COUNTS, "sha": "A" * 40}]},
        {"stats": [{**COUNTS, "sha": "g" * 40}]},
        {"stats": [{**COUNTS, "added": -1}]},
        {"stats": [{**COUNTS, "files": True}]},
        {"stats": [{**COUNTS, "removed": "1"}]},
        {"stats": [{**COUNTS, "raw_added": 1}]},
        {"stats": [{**COUNTS, "raw_removed": 0}]},
        {"stats": [{**COUNTS, "files": 2**63}]},
        {"stats": [{**COUNTS, "unknown": 1}]},
        pytest.param({"stats": []}, id="empty-batch"),
        pytest.param({"stats": [COUNTS] * 51}, id="oversized-batch"),
    ],
)
def test_line_stats_reject_invalid_shas_counts_and_fields(
    arguments: dict[str, Any],
) -> None:
    """Line-stat inputs reject malformed identities, invalid counts and oversized batches."""
    with pytest.raises(ValidationError):
        RecordLineStats.model_validate(arguments)


def test_merged_pr_cursor_slots_reuse_expire_and_enforce_caps(
    store: SqlAlchemyBetaFactoryStore,
    project: str,
    clock: FakeClock,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cursor slots remain bounded, rotate by age and retain their physical expiry."""
    from omnigent.factory.beta import store as beta_store
    from omnigent.server.auth import RESERVED_USER_LOCAL

    generation = "a" * 32
    position = (generation + ":" + "b" * 32).encode().hex()
    assert pr_metrics._cursor_key(None, 0, int(clock.now) // 86_400) == pr_metrics._cursor_key(
        RESERVED_USER_LOCAL, 0, int(clock.now) // 86_400
    )
    assert (
        len(
            {
                pr_metrics._cursor_key("alice@example.com", slot, int(clock.now) // 86_400)
                for slot in range(4)
            }
        )
        == 4
    )
    tokens = []
    for _ in range(5):
        tokens.append(
            pr_metrics._start_cursor(store, project, None, generation, 1, position, int(clock.now))
        )
        clock.now += 1
    assert [pr_metrics._parse_cursor(token)[1] for token in tokens] == [0, 1, 2, 3, 0]
    docs = store.get_docs(
        project,
        "merged_prs_cursor",
        [pr_metrics._cursor_key(None, i, int(clock.now) // 86_400) for i in range(4)],
    )
    assert len(docs) == 4
    assert (
        docs[pr_metrics._cursor_key(None, 0, int(clock.now) // 86_400)].payload["nonce"]
        == tokens[4].split(".")[3]
    )
    # An expired slot wins over an unused slot; a new slot wins over a live one.
    other = uuid.uuid4().hex
    first = pr_metrics._start_cursor(store, other, None, generation, 1, position, int(clock.now))
    clock.now += 900
    renewed = pr_metrics._start_cursor(store, other, None, generation, 1, position, int(clock.now))
    assert pr_metrics._parse_cursor(first)[1] == pr_metrics._parse_cursor(renewed)[1] == 0
    spec = kinds.DOC_KINDS["merged_prs_cursor"]
    monkeypatch.setitem(kinds.DOC_KINDS, "merged_prs_cursor", replace(spec, cap=4))
    with pytest.raises(pr_metrics.BetaRevisionConflictError):
        pr_metrics._start_cursor(
            store, project, "new@example.com", generation, 1, position, int(clock.now)
        )
    # If a new slot cannot fit, a caller's oldest existing slot is reused.
    monkeypatch.setitem(kinds.DOC_KINDS, "merged_prs_cursor", replace(spec, cap=1))
    assert (
        pr_metrics._parse_cursor(
            pr_metrics._start_cursor(store, other, None, generation, 1, position, int(clock.now))
        )[1]
        == 0
    )
    counts = _docs(db_uri, project, kinds.COUNTER_KIND_CODE)
    assert counts[b"total"][0]["n"] == counts[(120).to_bytes(2, "big")][0]["n"] == 4
    monkeypatch.setattr(beta_store, "PROJECT_DOC_CAP", 4)
    with pytest.raises(BetaCapError, match="all kinds"):
        store.put_doc(project, "line_stats", SHA, {"v": 1})
    # Each day creates fresh slots while the old ones retain their physical expiry.
    expiry = store.get_doc(
        other, "merged_prs_cursor", pr_metrics._cursor_key(None, 0, int(clock.now) // 86_400)
    ).expires_day
    assert expiry is not None
    clock.now = (expiry + 1) * 86_400
    monkeypatch.setattr(beta_store, "PROJECT_DOC_CAP", 50_000)
    monkeypatch.setitem(kinds.DOC_KINDS, "merged_prs_cursor", spec)
    fresh = pr_metrics._start_cursor(store, other, None, generation, 1, position, int(clock.now))
    assert fresh
    # Rollback: both deletion paths work with kind 120 absent from the registry.
    monkeypatch.delitem(kinds.DOC_KINDS, "merged_prs_cursor")
    assert store.purge_steps()[0]().deleted == 5
    assert len(_docs(db_uri, other, 120)) == 1
    assert _docs(db_uri, project, kinds.COUNTER_KIND_CODE)[b"total"][0]["n"] == 0
    monkeypatch.setitem(kinds.DOC_KINDS, "merged_prs_cursor", spec)
    clock.now += 1
    pr_metrics._start_cursor(store, project, None, generation, 1, position, int(clock.now))
    monkeypatch.delitem(kinds.DOC_KINDS, "merged_prs_cursor")
    while store.delete_project(project):
        pass
    assert _docs(db_uri, project, 120) == {}
