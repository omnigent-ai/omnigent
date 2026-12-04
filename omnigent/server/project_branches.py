"""A project role's branches: numbering, listing on the Team, merging back and retiring.

A branch is a side chat of a role's main session (see ``branch_identity``). It is
numbered per main session when it starts and listed under its role until it
retires. It never retires with its working state unreviewed: once it goes idle or
is archived without having proposed a merge, it is asked to draft one with
``sys_project_working_state_propose``; if it doesn't, the main session gets the
differences between the branch's copy and the main document instead. The branch
shows as merging until the main session records its decision, then retires: its
session is archived, so the chat stays in history and search, and its own memory
under ``/identities/<role>/branches/<session>/`` is deleted. Without project memory
there is no working state to review, so a finished branch simply retires.
"""

from __future__ import annotations

import difflib
from collections.abc import Iterable
from dataclasses import dataclass
from itertools import batched
from typing import Any

from omnigent.db.utils import shared_read_scope
from omnigent.server.project_memory import (
    branch_area,
    branch_working_state_path,
    merge_outcome_path,
    merge_proposal_path,
    project_memory_actor,
    working_state_path,
)

# Every branch label; only the server sets them (see the session label checks).
BRANCH_LABEL_PREFIX = "omnigent.project_branch_"
# The branch's number under its role, e.g. "1" shows as "Lead · 01".
BRANCH_NUMBER_LABEL = BRANCH_LABEL_PREFIX + "number"
# The role's display name at branching, so the rail can label the tab "Lead · 01".
BRANCH_ROLE_LABEL = BRANCH_LABEL_PREFIX + "role"
# When the branch was asked to draft its merge proposal.
BRANCH_PROMPTED_LABEL = BRANCH_LABEL_PREFIX + "merge_prompted_at"
# When the main session was sent the branch's differences instead.
BRANCH_FALLBACK_LABEL = BRANCH_LABEL_PREFIX + "merge_fallback_at"
# Set once a branch is retired, so the loop never revisits it.
BRANCH_RETIRED_LABEL = BRANCH_LABEL_PREFIX + "retired"
# A branch with no turn for this long is wrapped up; a project may set ``branch_idle_hours``.
DEFAULT_IDLE_HOURS = 72.0
# How long an asked branch has to propose before the main session gets its differences.
DEFAULT_MERGE_GRACE_MINUTES = 30.0
# Side chats read per main session; far more than a role keeps.
_MAX_SIDE_CHATS = 200
# Side chats read per batched conversation read, to keep each query's id list bounded.
_SIDE_CHAT_READ_CHUNK = 500
# The differences sent to the main session are cut to this many characters.
_MAX_DIFF_CHARS = 8000


@dataclass(frozen=True)
class Branch:
    session_id: str
    number: int
    title: str | None
    activity_at: int
    archived: bool
    retired: bool
    busy: bool = False
    prompted_at: float | None = None
    fallback_at: float | None = None


def _number(labels: dict[str, str], key: str) -> float | None:
    try:
        return float(labels[key]) if key in labels else None
    except ValueError:
        return None


def _branches(conversations: Iterable[Any]) -> list[Branch]:
    """The numbered branches among *conversations*, by number."""
    found: list[Branch] = []
    for conversation in conversations:
        labels = conversation.labels or {}
        number = _number(labels, BRANCH_NUMBER_LABEL)
        if number is None:
            continue
        found.append(
            Branch(
                session_id=conversation.id,
                number=int(number),
                title=conversation.title,
                activity_at=int(conversation.updated_at or conversation.created_at or 0),
                archived=bool(conversation.archived),
                retired=labels.get(BRANCH_RETIRED_LABEL) == "1",
                busy=getattr(conversation, "live_status", None) in ("running", "waiting"),
                prompted_at=_number(labels, BRANCH_PROMPTED_LABEL),
                fallback_at=_number(labels, BRANCH_FALLBACK_LABEL),
            )
        )
    return sorted(found, key=lambda branch: branch.number)


def list_branches(conversations: Any, main_session_id: str) -> list[Branch]:
    """Every numbered branch of *main_session_id*, live or not, by number.

    Two queries however many side chats there are: their ids, then one batched read.
    """
    side_ids = conversations.list_side_chat_ids(main_session_id, limit=_MAX_SIDE_CHATS)
    return _branches(conversations.get_conversations(side_ids).values() if side_ids else [])


def next_branch_number(conversations: Any, main_session_id: str, new_session_id: str) -> int:
    """One past the highest number any branch of the main session has had, so none is reused."""
    numbers = [
        branch.number
        for branch in list_branches(conversations, main_session_id)
        if branch.session_id != new_session_id
    ]
    return max(numbers, default=0) + 1


@dataclass(frozen=True)
class MergeState:
    """How far a branch's working state got toward the main document."""

    proposed: bool
    decided: bool


def merge_state(memory: Any, project_id: str, role_id: str, session_id: str) -> MergeState:
    """Whether the branch proposed a merge, and whether the main session decided on it."""
    actor = project_memory_actor(project_id)
    return MergeState(
        proposed=memory.get(actor, merge_proposal_path(role_id, session_id)) is not None,
        decided=memory.get(actor, merge_outcome_path(role_id, session_id)) is not None,
    )


def team_branches_by_role(
    conversations: Any, memory: Any | None, project_id: str, main_sessions: dict[str, str]
) -> dict[str, list[dict[str, Any]]]:
    """The branches the Team lists under each role: every one not yet retired.

    *main_sessions* maps each role id to its main session id. The side chats of
    every main session come from one query and one batched read.
    """
    # The conversation reads share one pooled connection.
    with shared_read_scope():
        side_ids = conversations.list_side_chat_ids_by_parent(
            list(main_sessions.values()), limit_per_parent=_MAX_SIDE_CHATS
        )
        rows: dict[str, Any] = {}
        for chunk in batched(
            dict.fromkeys(i for ids in side_ids.values() for i in ids), _SIDE_CHAT_READ_CHUNK
        ):
            rows.update(conversations.get_conversations(list(chunk)))
    live = {
        role_id: [
            branch
            for branch in _branches(rows[i] for i in side_ids[main_session_id] if i in rows)
            if not branch.retired
        ]
        for role_id, main_session_id in main_sessions.items()
    }
    # A decided branch retires on the loop's next pass, so a proposal is all to check:
    # one read for every branch whose labels don't already show it merging.
    unsure = [
        merge_proposal_path(role_id, branch.session_id)
        for role_id, branches in live.items()
        for branch in branches
        if not _merging_by_labels(branch)
    ]
    proposed: set[str] = set()
    if memory is not None and unsure:
        # A separate scope: a remote memory store's reads must not pin the database connection.
        with shared_read_scope():
            proposed = memory.existing_paths(project_memory_actor(project_id), unsure)
    return {
        role_id: [
            _team_entry(
                branch,
                merging=_merging_by_labels(branch)
                or merge_proposal_path(role_id, branch.session_id) in proposed,
            )
            for branch in branches
        ]
        for role_id, branches in live.items()
    }


def _merging_by_labels(branch: Branch) -> bool:
    return branch.archived or branch.prompted_at is not None or branch.fallback_at is not None


def _team_entry(branch: Branch, *, merging: bool) -> dict[str, Any]:
    return {
        "session_id": branch.session_id,
        "number": branch.number,
        "title": branch.title,
        "last_activity_at": branch.activity_at,
        "busy": branch.busy,
        "merging": merging,
    }


def idle_seconds(config: dict[str, Any]) -> float:
    """How long a branch may go without a turn before it is wrapped up."""
    return _positive(config.get("branch_idle_hours"), DEFAULT_IDLE_HOURS) * 3600


def merge_grace_seconds(config: dict[str, Any]) -> float:
    """How long an asked branch has to propose before the main session gets its differences."""
    return _positive(config.get("branch_merge_grace_minutes"), DEFAULT_MERGE_GRACE_MINUTES) * 60


def _positive(value: Any, default: float) -> float:
    valid = isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0
    return float(value) if valid else default


RETIRE, ASK_BRANCH, SEND_DIFFERENCES = "retire", "ask_branch", "send_differences"


def next_step(
    branch: Branch,
    state: MergeState | None,
    *,
    idle_after: float,
    grace: float,
    now: float,
) -> str | None:
    """What the loop does with *branch* now, if anything.

    ``state`` is ``None`` without project memory: there is no working state to merge,
    so a finished branch just retires.
    """
    if branch.retired:
        return None
    if state is not None and state.decided:
        # A branch often answers its outcome message; let that turn finish first.
        return None if branch.busy else RETIRE
    finished = branch.archived or now - branch.activity_at >= idle_after
    if state is None:
        # Without project memory there is no working state to review.
        return RETIRE if finished and not branch.busy else None
    if state.proposed or branch.fallback_at is not None:
        return None  # Waiting for the main session's decision.
    if branch.prompted_at is None:
        if not finished:
            return None
        # An archived branch can't be woken to draft one.
        return SEND_DIFFERENCES if branch.archived else ASK_BRANCH
    if branch.archived or now - branch.prompted_at >= grace:
        return SEND_DIFFERENCES
    return None


def ask_branch_message(idle_hours: float) -> str:
    """The note asking a finished branch to draft its merge proposal."""
    return (
        f"[Branch merge] This branch has had no turn for {idle_hours:g} hours, so it is being "
        "wrapped up. Before it closes, propose what the role's main working state should take "
        "from your thread: call sys_project_working_state_propose with what changed and the "
        "edits to make. If nothing from your thread matters to the main working state, "
        "propose that and say so. Then stop."
    )


def branch_differences(memory: Any, project_id: str, role_id: str, session_id: str) -> str | None:
    """How the branch's working-state copy differs from the main one, or ``None`` if it doesn't."""
    actor = project_memory_actor(project_id)
    copy = memory.get(actor, branch_working_state_path(role_id, session_id))
    if copy is None:
        return None
    main = memory.get(actor, working_state_path(role_id))
    lines = difflib.unified_diff(
        (main.content if main is not None else "").splitlines(),
        copy.content.splitlines(),
        "main working state",
        "branch copy",
        lineterm="",
    )
    diff = "\n".join(lines)
    if not diff:
        return None
    return diff if len(diff) <= _MAX_DIFF_CHARS else diff[:_MAX_DIFF_CHARS] + "\n… (cut)"


def differences_message(name: str, session_id: str, role_id: str, diff: str) -> str:
    """The note giving the main session a branch's differences to decide on."""
    return (
        f"[Branch merge] Your branch {name} (`{session_id}`) is finished but didn't propose a "
        "merge. Here is how its working-state copy differs from yours:\n"
        f"```diff\n{diff}\n```\n"
        f"You are the only writer of {working_state_path(role_id)}: fold in what's relevant "
        'with memory_write, or decline ("nothing relevant" is a fine reason). Then call '
        f"sys_project_working_state_resolve with branch_session_id={session_id}, the outcome "
        "and a short reason."
    )


def record_no_changes(memory: Any, project_id: str, role_id: str, session_id: str) -> None:
    """Decide a branch with nothing to merge, so it can retire without the main session."""
    memory.write(
        project_memory_actor(project_id),
        merge_outcome_path(role_id, session_id),
        f"Outcome: declined\nBranch: {session_id}\nReason: its working state had no changes "
        "from the main one.",
        f"Working-state proposal from branch {session_id}: declined (no changes)",
    )


def delete_branch_memory(memory: Any, project_id: str, role_id: str, session_id: str) -> int:
    """Delete everything under the branch's memory area; return how many entries went."""
    actor = project_memory_actor(project_id)
    prefix = branch_area(role_id, session_id)
    token = None
    paths: list[str] = []
    while True:
        page = memory.list(actor, path_prefix=prefix, page_token=token)
        paths.extend(entry.path for entry in page.entries)
        token = page.next_page_token
        if not token:
            break
    return sum(bool(memory.delete(actor, path)) for path in paths)
