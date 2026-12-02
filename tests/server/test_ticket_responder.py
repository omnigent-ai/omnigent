import pytest

from omnigent.server.project_ticket_notifications import person_label
from omnigent.server.ticket_responder import ROUTER, assignee_name, copy_source, responder_order


def _order(**overrides):
    inputs = {
        "linked": ["old-worker", "reviewer", "worker"],
        "routers": {"lead"},
        "reviewer": "reviewer",
        "assignee": None,
        "asker": None,
        "commenters": [],
    }
    return responder_order(**{**inputs, **overrides})


def test_defaults_to_the_newest_worker_then_reviewer_then_router() -> None:
    assert _order() == ["worker", "old-worker", "reviewer", ROUTER]


def test_the_most_recent_commenter_is_the_active_worker() -> None:
    assert _order(commenters=["old-worker", "worker"])[0] == "old-worker"


def test_answers_go_to_the_asker_or_latest_commenter_even_the_router() -> None:
    assert _order(asker="reviewer", commenters=["worker"])[:2] == ["reviewer", "worker"]
    assert _order(commenters=["lead", "worker"])[0] is ROUTER
    # A cc'd persona that isn't linked still gets the reply to its own comment.
    assert _order(commenters=["pm"])[0] == "pm"


def test_the_reviewers_latest_comment_counts_only_in_review() -> None:
    assert _order(commenters=["reviewer", "old-worker"])[0] == "old-worker"
    assert _order(commenters=["reviewer", "old-worker"], in_review=True)[0] == "reviewer"
    # An open ask from the Reviewer is still answered to it.
    assert _order(asker="reviewer", commenters=["reviewer"])[0] == "reviewer"


def test_assignee_outranks_the_worker_heuristic() -> None:
    assert _order(assignee="old-worker", commenters=[])[0] == "old-worker"


def test_no_worker_falls_back_to_the_router() -> None:
    assert _order(linked=["lead"]) == [ROUTER]
    # An unlinked Reviewer isn't woken by default.
    assert _order(linked=[]) == [ROUTER]


def test_assignee_name_reads_the_label() -> None:
    assert (
        assignee_name([{"key": "kind", "value": "ux"}, {"key": "assignee", "value": " PM "}])
        == "PM"
    )
    assert assignee_name([{"key": "assignee", "value": ""}]) is None
    assert assignee_name(None) is None


@pytest.mark.parametrize(
    ("labels", "source"),
    [
        ({"omnigent.fork.source_id": "lead"}, "lead"),
        ({"omnigent.side_chat.source_id": "role"}, "role"),
        # A copy the scheduler or an agent started is a session of its own.
        (
            {"omnigent.side_chat.source_id": "role", "omnigent.scheduled_task_initial_run": "r"},
            None,
        ),
        ({"omnigent.fork.source_id": "lead", "omnigent.created_by_session_id": "lead"}, None),
        ({}, None),
        (None, None),
    ],
)
def test_copy_source_names_what_a_persons_fork_or_side_chat_copies(labels, source) -> None:
    assert copy_source(labels) == source


class _Names:
    def __init__(self, names: dict[str, str] | None = None, *, fails: bool = False) -> None:
        self.names = names or {}
        self.fails = fails

    def display_names(self, user_ids: list[str]) -> dict[str, str]:
        if self.fails:
            raise RuntimeError("directory unavailable")
        return {user_id: self.names.get(user_id, user_id) for user_id in user_ids}


def test_a_turn_names_the_person_by_display_name_and_sign_in_id() -> None:
    user = "ann@example.com"
    assert person_label(_Names({user: "Ann Lee"}), user) == "Ann Lee (ann@example.com)"
    # No name on record, no directory, or a lookup that fails: the sign-in ID alone.
    assert person_label(_Names(), user) == user
    assert person_label(None, user) == user
    assert person_label(_Names(fails=True), user) == user
    # A name always stays on one line, ahead of the person's own text.
    assert person_label(_Names({user: "Ann\nLee"}), user) == "Ann Lee (ann@example.com)"
