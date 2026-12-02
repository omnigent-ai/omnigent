"""Review-step helpers: approval gating, superseding SHAs and the escalation reminder."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from omnigent.errors import OmnigentError
from omnigent.server.persona_mentions import Mention
from omnigent.server.ticket_review import (
    approval_keys,
    check_approval_change,
    find_reviewer,
    is_approval_label,
    is_reviewer_session,
    other_repository_approvals,
    superseding_sha,
    to_reviewer_message,
)

REVIEWER = Mention("rev", "Reviewer")
SHA_A, SHA_B = "a" * 40, "b" * 40


def test_only_the_reviewer_or_owner_sets_a_full_sha_approval() -> None:
    check_approval_change(None, SHA_A, author_session_id="s", author_is_reviewer=True)
    check_approval_change(None, SHA_A, author_session_id=None, author_is_reviewer=False)
    check_approval_change(SHA_A, None, author_session_id="worker", author_is_reviewer=False)
    with pytest.raises(OmnigentError, match="Only the Reviewer"):
        check_approval_change(None, SHA_A, author_session_id="worker", author_is_reviewer=False)
    with pytest.raises(OmnigentError, match="40-character"):
        check_approval_change(None, "A" * 40, author_session_id=None, author_is_reviewer=False)


def test_reviewer_is_found_by_name_and_session_label() -> None:
    assert find_reviewer([Mention("pm", "PM"), Mention("rev", "reviewer")]).id == "rev"
    assert find_reviewer([Mention("pm", "PM")]) is None
    labelled = SimpleNamespace(labels={"omnigent.project_identity_id": "rev"})
    assert is_reviewer_session(labelled, REVIEWER)
    assert not is_reviewer_session(SimpleNamespace(labels={}), REVIEWER)


def test_a_different_sha_supersedes_the_approval_and_round_three_escalates() -> None:
    assert superseding_sha(f"rebased to {SHA_B}", SHA_A) == SHA_B
    assert superseding_sha(f"still {SHA_A}", SHA_A) is None
    # Restating the approved head with its base doesn't clear the approval.
    assert superseding_sha(f"still at {SHA_A}, on base {'c' * 40}", SHA_A) is None
    assert superseding_sha(f"new {SHA_B}", None) is None
    ticket = {"id": "t", "title": "T"}
    assert "escalate" not in to_reviewer_message(ticket, "fixed", "w", rounds=2)
    assert "round 3 without approval" in to_reviewer_message(ticket, "fixed", "w", rounds=3)


def test_another_repositorys_approved_commit_keeps_the_approval_and_a_new_one_clears_it() -> None:
    labels = [
        {"key": "approved", "value": SHA_A},
        {"key": "approved-docs", "value": SHA_B},
        {"key": "approved-notes", "value": "not a sha"},
        {"key": "risk", "value": "review rules"},
    ]
    assert [
        key for key in ("approved", "approved-docs", "approved-", "risk") if is_approval_label(key)
    ] == ["approved", "approved-docs"]
    assert approval_keys(labels, [{"key": "approved-site"}]) == [
        "approved",
        "approved-docs",
        "approved-notes",
        "approved-site",
    ]
    others = other_repository_approvals(labels)
    assert others == {SHA_B}
    # Landing or reporting the docs repository's approved commit keeps `approved`.
    assert superseding_sha(f"Landed docs {SHA_B} on main", SHA_A, others) is None
    # Any other commit could be a new head in the approved commit's repository.
    newer = "c" * 40
    assert superseding_sha(f"New head {newer}", SHA_A, others) == newer


def test_only_a_ticket_before_landing_can_have_its_approval_superseded() -> None:
    from omnigent.server.ticket_review import approval_can_be_superseded

    stages = ["open", "in_progress", "code_review", "implemented", "done", "merged"]
    assert [approval_can_be_superseded(stage, stages, "code_review") for stage in stages] == [
        True,
        True,
        True,
        False,
        False,
        False,
    ]
    assert not approval_can_be_superseded(None, stages, "code_review")
    assert not approval_can_be_superseded("gone", stages, "code_review")
    # Any ID works for the review stage, like the default board's `review`.
    default = ["open", "in_progress", "review", "done"]
    assert [approval_can_be_superseded(stage, default, "review") for stage in default] == [
        True,
        True,
        True,
        False,
    ]
    # Without a review stage, the last two stages are landed and complete.
    assert [approval_can_be_superseded(stage, default, None) for stage in default] == [
        True,
        True,
        False,
        False,
    ]


def _board(*stages: tuple[str, str]) -> list[dict[str, str]]:
    return [{"id": stage_id, "name": name} for stage_id, name in stages]


@pytest.mark.parametrize(
    ("stages", "config", "expected"),
    [
        # This project's board, and the default one.
        (
            _board(("open", "Pending"), ("in_progress", "Working"), ("code_review", "Review"))
            + _board(("done", "Verified"), ("merged", "Merged")),
            {},
            "code_review",
        ),
        (_board(("open", "Open"), ("review", "Review"), ("done", "Done")), {}, "review"),
        # Another project's "Agent review", with ID `review`.
        (_board(("open", "Open"), ("review", "Agent review"), ("done", "Done")), {}, "review"),
        # A stage added on the board gets a generated ID; its name finds it.
        (_board(("open", "Open"), ("stage-x1", "Code Review"), ("done", "Done")), {}, "stage-x1"),
        # Both IDs: `code_review` wins, as when `review` meant something else.
        (
            _board(("open", "Open"), ("code_review", "Review"), ("review", "Implemented"))
            + _board(
                ("done", "Done"),
            ),
            {},
            "code_review",
        ),
        # The project's pick wins; a pick of a stage that's gone falls back.
        (
            _board(("open", "Open"), ("qa", "QA"), ("code_review", "Review"), ("done", "Done")),
            {"review": {"stage": "qa"}},
            "qa",
        ),
        (
            _board(("open", "Open"), ("code_review", "Review"), ("done", "Done")),
            {"review": {"stage": "gone"}},
            "code_review",
        ),
        # Nothing to find, a name that only contains the letters, or only the ends.
        (_board(("open", "Open"), ("qa", "QA"), ("done", "Done")), {}, None),
        (_board(("open", "Open"), ("deploy", "Preview deploy"), ("done", "Done")), {}, None),
        (_board(("review", "Review"), ("doing", "Doing"), ("code_review", "Done")), {}, None),
        (
            _board(("open", "Open"), ("qa", "QA"), ("done", "Done")),
            {"review": {"stage": "open"}},
            None,
        ),
    ],
)
def test_the_review_stage_is_the_projects_own(stages, config, expected) -> None:
    from omnigent.entities.project_ticket import review_stage_id

    assert review_stage_id(stages, config) == expected


def test_the_reliability_loop_follows_the_same_review_stage() -> None:
    from omnigent.server.project_reliability import ship_stage_id

    board = _board(("open", "Open"), ("review", "Agent review"), ("done", "Verified"))
    board += _board(("merged", "Merged"))
    # Verified after the review stage holds finished work waiting to ship.
    assert ship_stage_id(board) == "done"
    custom = _board(("open", "Open"), ("qa", "QA"), ("done", "Verified"), ("merged", "Merged"))
    assert ship_stage_id(custom) is None
    assert ship_stage_id(custom, {"review": {"stage": "qa"}}) == "done"
