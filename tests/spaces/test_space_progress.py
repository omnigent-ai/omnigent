"""Action progress, derived from the sessions doing the work, through SpaceService."""

from __future__ import annotations

import time
from dataclasses import replace
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest

from omnigent.spaces import progress as progress_module
from omnigent.spaces import service as service_module
from omnigent.spaces.documents import StoreLimits
from omnigent.spaces.progress import (
    Delivery,
    SessionState,
    SessionStateReader,
    derive_ledger_progress,
    derive_progress,
)
from omnigent.spaces.service import SpaceService
from omnigent.stores.space_store import InvalidInput, NotFound
from tests.spaces.conftest import EDIT, Fixture
from tests.spaces.test_space_service import publish_actions_board

NOW = 1_800_000_000


class FakeConversations:
    """Sessions as the conversation store records them; liveness is the runner's stamp."""

    def __init__(self) -> None:
        self.rows: dict[str, SimpleNamespace] = {}
        self.reads: list[tuple] = []

    def add(
        self,
        session_id: str,
        *,
        parent: str | None = None,
        created: int = NOW - 600,
        updated: int = NOW - 600,
        status: str | None = "idle",
        seen: int | None = NOW,
        pending: int = 0,
        labels: dict | None = None,
        background: bool = False,
        bound: bool = False,
        family: str | None = None,
    ) -> None:
        root = self.rows[parent].root_conversation_id if parent else session_id
        self.rows[session_id] = SimpleNamespace(
            id=session_id,
            created_at=created,
            updated_at=updated,
            parent_conversation_id=parent,
            root_conversation_id=root,
            live_status=status,
            runner_last_seen=seen,
            runner_id="runner_1" if bound else None,
            host_id=None,
            pending_elicitation_count=pending,
            labels=labels or {},
            background_work_running=background,
            family_id=family,
        )

    def set(self, session_id: str, **changes: Any) -> None:
        fields = {"status": "live_status", "updated": "updated_at", "seen": "runner_last_seen"}
        for key, value in changes.items():
            setattr(self.rows[session_id], fields.get(key, key), value)

    def get_conversations(self, ids: list[str]) -> dict:
        return {session_id: self.rows[session_id] for session_id in ids if session_id in self.rows}

    def list_conversations(
        self,
        *,
        limit: int,
        kind: Any,
        include_archived: bool,
        root_conversation_id: str | None = None,
        owned_by: str | None = None,
    ):
        assert kind is None and include_archived
        self.reads.append(("list", root_conversation_id, owned_by, limit))
        rows = [
            row
            for row in self.rows.values()
            if root_conversation_id is None or row.root_conversation_id == root_conversation_id
        ]
        ordered = sorted(rows, key=lambda row: -row.created_at)
        return SimpleNamespace(data=ordered[:limit], has_more=len(ordered) > limit)

    def list_spawn_tree(self, root_conversation_id: str, *, limit: int):
        self.reads.append(("tree", root_conversation_id, limit))
        rows = [
            row for row in self.rows.values() if row.root_conversation_id == root_conversation_id
        ]
        ordered = sorted(rows, key=lambda row: -row.created_at)
        return SimpleNamespace(data=ordered[:limit], has_more=len(ordered) > limit)

    def get_session_families(self, family_ids: list[str]) -> dict:
        self.reads.append(("families", tuple(family_ids), None))
        return {
            family: [row for row in self.rows.values() if row.family_id == family]
            for family in family_ids
        }


@pytest.fixture
def clock(monkeypatch):
    current = {"now": NOW}
    fake_time = SimpleNamespace(time=lambda: current["now"])
    monkeypatch.setattr(service_module, "time", fake_time)
    monkeypatch.setattr(progress_module, "time", fake_time)
    return current


def progress_service(
    spaces: Fixture, conversations: FakeConversations, readable=lambda _: True, actor: int = 1
) -> SpaceService:
    return spaces.service(actor, SessionStateReader(conversations, readable))


def request_and_deliver(
    service: SpaceService, app: dict, card: str, session_id: str = "s_space"
) -> str:
    action = service.request_action(
        app["id"],
        {"action": "run_card", "params": {"cardId": card}, "operation_id": f"req-{card}"},
    )
    service.record_delivery(app["id"], action["id"], {"session_id": session_id})
    return action["id"]


def status(service: SpaceService, app: dict, action_id: str) -> tuple[str, str | None]:
    item = service.action_progress(app["id"], [action_id])["items"][0]
    return item["status"], item.get("reason")


def test_an_action_runs_while_its_space_session_works_and_settles_when_the_session_stops(
    spaces: Fixture, clock: dict
) -> None:
    conversations = FakeConversations()
    conversations.add("s_space")
    service = progress_service(spaces, conversations)
    app = publish_actions_board(service)
    service.set_space_session(app["id"], {"session_id": "s_space"})
    action = service.request_action(
        app["id"], {"action": "run_card", "params": {"cardId": "c1"}, "operation_id": "r1"}
    )
    assert status(service, app, action["id"]) == ("pending", None)

    service.record_delivery(app["id"], action["id"], {"session_id": "s_space"})
    assert status(service, app, action["id"]) == ("queued", None)
    conversations.set("s_space", status="running", updated=NOW + 5)
    assert status(service, app, action["id"]) == ("running", None)

    # The agent never reports; the session stopping still ends the action.
    conversations.set("s_space", status="idle", updated=NOW + 60)
    assert status(service, app, action["id"]) == ("finished_unreported", None)

    entry = service.list_actions(app["id"])["items"][0]
    service.update_action(
        app["id"],
        {"id": entry["id"], "if_version": entry["version"], "operation_id": "u", "state": "done"},
    )
    assert status(service, app, action["id"]) == ("done", None)


def test_an_action_waits_while_a_stopped_space_session_wakes_up(
    spaces: Fixture, clock: dict
) -> None:
    conversations = FakeConversations()
    # The space session's runner stopped long ago.
    conversations.add("s_space", seen=NOW - 3600)
    service = progress_service(spaces, conversations)
    app = publish_actions_board(service)
    service.set_space_session(app["id"], {"session_id": "s_space"})
    action_id = request_and_deliver(service, app, "c1")

    # The delivered message marks the session working before its runner is back: it is starting.
    conversations.set("s_space", status="running", updated=NOW + 1)
    clock["now"] = NOW + 30
    assert status(service, app, action_id) == ("queued", None)
    conversations.set("s_space", seen=NOW + 40)
    clock["now"] = NOW + 45
    assert status(service, app, action_id) == ("running", None)

    # A runner that never comes back still ends the action.
    conversations.set("s_space", seen=NOW - 3600)
    clock["now"] = NOW + 11 * 60
    assert status(service, app, action_id) == ("interrupted", "runner_offline")


def test_a_session_bound_to_a_runner_that_never_reported_in_is_not_online(
    spaces: Fixture, clock: dict
) -> None:
    conversations = FakeConversations()
    # Bound to a host's runner, with no heartbeat yet: starting, or gone, not in-process.
    conversations.add("s_space", seen=None, bound=True)
    service = progress_service(spaces, conversations)
    app = publish_actions_board(service)
    service.set_space_session(app["id"], {"session_id": "s_space"})
    action_id = request_and_deliver(service, app, "c1")
    conversations.set("s_space", status="running", updated=NOW + 1)

    clock["now"] = NOW + 30
    assert status(service, app, action_id) == ("queued", None)
    clock["now"] = NOW + 11 * 60
    assert status(service, app, action_id) == ("interrupted", "runner_offline")


def test_an_independent_worker_does_not_borrow_its_creators_heartbeat(
    spaces: Fixture, clock: dict
) -> None:
    conversations = FakeConversations()
    conversations.add("s_space", seen=NOW, family="f_space")
    service = progress_service(spaces, conversations)
    app = publish_actions_board(service)
    service.set_space_session(app["id"], {"session_id": "s_space"})
    action_id = request_and_deliver(service, app, "c1")
    # Started by the space session but bound to its own runner, which never reported in.
    conversations.add(
        "s_worker",
        created=NOW + 1,
        status="running",
        updated=NOW + 1,
        seen=None,
        bound=True,
        labels={"omnigent.created_by_session_id": "s_space"},
        family="f_space",
    )
    conversations.set("s_space", status="idle", updated=NOW + 2, seen=NOW + 11 * 60)

    clock["now"] = NOW + 11 * 60
    # The healthy creator says nothing about the worker's own runner.
    assert status(service, app, action_id) == ("interrupted", "runner_offline")


def test_an_action_stays_running_while_not_every_session_could_be_read(
    spaces: Fixture, clock: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(progress_module, "MAX_CHILD_SESSIONS", 2)
    conversations = FakeConversations()
    conversations.add("s_space")
    service = progress_service(spaces, conversations)
    app = publish_actions_board(service)
    service.set_space_session(app["id"], {"session_id": "s_space"})
    action_id = request_and_deliver(service, app, "c1")
    # An older worker the action started, then newer, idle children that fill the listing.
    conversations.add(
        "s_worker", parent="s_space", created=NOW + 1, status="running", updated=NOW + 5
    )
    for n in range(3):
        conversations.add(f"s_new{n}", parent="s_space", created=NOW + 10 + n, updated=NOW + 12)
    conversations.set("s_space", updated=NOW + 20)
    clock["now"] = NOW + 30

    assert status(service, app, action_id) == ("running", "sessions_not_all_read")


def test_a_child_session_keeps_the_action_running_after_the_space_session_hands_it_off(
    spaces: Fixture, clock: dict
) -> None:
    conversations = FakeConversations()
    conversations.add("s_space")
    conversations.add(
        "s_old_child", parent="s_space", created=NOW - 300, status="running", updated=NOW
    )
    service = progress_service(spaces, conversations)
    app = publish_actions_board(service)
    service.set_space_session(app["id"], {"session_id": "s_space"})
    action_id = request_and_deliver(service, app, "c1")

    conversations.add(
        "s_child",
        parent="s_space",
        created=NOW + 3,
        status="running",
        updated=NOW + 10,
        seen=None,
    )
    conversations.set("s_space", status="idle", updated=NOW + 4)
    # The child runs in the space session's runner and has no stamp of its own.
    assert status(service, app, action_id) == ("running", None)
    conversations.add(
        "s_grandchild",
        parent="s_child",
        created=NOW + 20,
        status="waiting",
        updated=NOW + 20,
        pending=1,
        seen=None,
    )
    conversations.set("s_child", status="idle", updated=NOW + 21)
    assert status(service, app, action_id) == ("needs_input", None)

    # The runner goes away mid-action: the question is still open, so the action still waits for
    # the person. Once it is gone too, the action is interrupted, not left running.
    conversations.set("s_space", seen=NOW - 600)
    assert status(service, app, action_id) == ("needs_input", None)
    conversations.rows["s_grandchild"].pending_elicitation_count = 0
    assert status(service, app, action_id) == ("interrupted", "runner_offline")
    item = service.action_progress(app["id"], [action_id])["items"][0]
    assert "s_old_child" not in item["session_ids"]


def test_the_session_an_agent_records_on_the_action_is_the_one_followed(
    spaces: Fixture, clock: dict
) -> None:
    conversations = FakeConversations()
    conversations.add("s_space")
    conversations.add("s_worker", created=NOW + 2, status="running", updated=NOW + 5)
    service = progress_service(spaces, conversations)
    app = publish_actions_board(service)
    service.set_space_session(app["id"], {"session_id": "s_space"})
    action_id = request_and_deliver(service, app, "c1")
    entry = service.list_actions(app["id"])["items"][0]
    service.update_action(
        app["id"],
        {
            "id": entry["id"],
            "if_version": entry["version"],
            "operation_id": "u",
            "state": "running",
            "session_id": "s_worker",
        },
    )

    assert status(service, app, action_id) == ("running", None)
    conversations.set("s_worker", status="failed", updated=NOW + 30, labels={})
    assert status(service, app, action_id) == ("interrupted", "session_failed")


def test_a_later_action_waits_while_the_space_session_works_on_an_earlier_one(
    spaces: Fixture, clock: dict
) -> None:
    conversations = FakeConversations()
    conversations.add("s_space", status="running", updated=NOW)
    service = progress_service(spaces, conversations)
    app = publish_actions_board(service)
    service.set_space_session(app["id"], {"session_id": "s_space"})
    first = request_and_deliver(service, app, "c1")
    clock["now"] = NOW + 10
    second = request_and_deliver(service, app, "c2")

    assert status(service, app, first) == ("running", None)
    assert status(service, app, second) == ("queued", None)


@pytest.mark.parametrize("unrelated", [False, True], ids=["few", "long_history"])
@pytest.mark.parametrize("settles", ["idle", "offline"])
def test_asking_again_for_an_open_action_joins_it(
    spaces: Fixture,
    clock: dict,
    monkeypatch: pytest.MonkeyPatch,
    unrelated: bool,
    settles: str,
) -> None:
    conversations = FakeConversations()
    conversations.add("s_space", status="running", updated=NOW)
    if unrelated:
        # Unrelated sessions, all from before the delivery: they say nothing about this
        # action, so it still settles.
        for n in range(4):
            conversations.add(f"s_other{n}", created=NOW - 900 + n, updated=NOW - 900 + n)
    service = progress_service(spaces, conversations)
    app = publish_actions_board(service)
    service.set_space_session(app["id"], {"session_id": "s_space"})
    first = request_and_deliver(service, app, "c1")

    again = service.request_action(
        app["id"], {"action": "run_card", "params": {"cardId": "c1"}, "operation_id": "r2"}
    )
    other = service.request_action(
        app["id"], {"action": "run_card", "params": {"cardId": "c2"}, "operation_id": "r3"}
    )
    assert (again["id"], again["merged"]) == (first, True)
    assert other["merged"] is False and other["id"] != first

    if settles == "idle":
        conversations.set("s_space", status="idle", updated=NOW + 60)
        assert status(service, app, first) == ("finished_unreported", None)
    else:
        # Its runner stopped reporting and stayed gone past the start grace.
        conversations.set("s_space", seen=NOW - 3600, runner_id="runner_1")
        clock["now"] = NOW + progress_module.RUNNER_START_GRACE_S + 1
        assert status(service, app, first) == ("interrupted", "runner_offline")
    fresh = service.request_action(
        app["id"], {"action": "run_card", "params": {"cardId": "c1"}, "operation_id": "r4"}
    )
    assert fresh["merged"] is False and fresh["id"] != first


def test_actions_that_never_start_or_never_arrive_are_interrupted(
    spaces: Fixture, clock: dict
) -> None:
    conversations = FakeConversations()
    conversations.add("s_space")
    service = progress_service(spaces, conversations)
    app = publish_actions_board(service)
    service.set_space_session(app["id"], {"session_id": "s_space"})
    delivered = request_and_deliver(service, app, "c1")
    undelivered = service.request_action(
        app["id"], {"action": "run_card", "params": {"cardId": "c2"}, "operation_id": "r2"}
    )["id"]

    clock["now"] = NOW + progress_module.START_GRACE_S + 1
    assert status(service, app, delivered) == ("interrupted", "not_started")
    assert status(service, app, undelivered) == ("pending", None)
    clock["now"] = NOW + service_module.UNDELIVERED_TTL_S + 1
    assert status(service, app, undelivered) == ("interrupted", "not_delivered")


def test_a_question_open_on_the_action_session_is_needs_input_whatever_its_runner_reports(
    spaces: Fixture, clock: dict
) -> None:
    conversations = FakeConversations()
    # The session stopped reporting from its runner, and a question is still open in it.
    conversations.add("s_space", status="idle", pending=1, seen=NOW - 3600)
    service = progress_service(spaces, conversations)
    app = publish_actions_board(service)
    service.set_space_session(app["id"], {"session_id": "s_space"})
    action_id = request_and_deliver(service, app, "c1")

    assert status(service, app, action_id) == ("needs_input", None)
    # Past the start grace period it still waits for the answer, not "never started".
    clock["now"] = NOW + progress_module.START_GRACE_S + 2
    assert status(service, app, action_id) == ("needs_input", None)


def test_deliveries_go_only_to_the_callers_own_space_session_and_unreadable_sessions_stay_private(
    spaces: Fixture, clock: dict
) -> None:
    conversations = FakeConversations()
    conversations.add("s_space", status="running", updated=NOW)
    conversations.add("s_someone_else", status="running", updated=NOW)
    hidden = {"s_someone_else"}
    service = progress_service(
        spaces, conversations, readable=lambda session_id: session_id not in hidden
    )
    app = publish_actions_board(service)
    # Only a session the viewer can read becomes their space session.
    with pytest.raises(NotFound):
        service.set_space_session(app["id"], {"session_id": "s_someone_else"})
    with pytest.raises(NotFound):
        service.set_space_session(app["id"], {"session_id": "s_made_up"})
    service.set_space_session(app["id"], {"session_id": "s_space"})
    action = service.request_action(
        app["id"], {"action": "run_card", "params": {"cardId": "c1"}, "operation_id": "r1"}
    )

    with pytest.raises(InvalidInput):
        service.record_delivery(app["id"], action["id"], {"session_id": "s_someone_else"})
    with pytest.raises(NotFound):
        service.record_delivery(app["id"], "f" * 32, {"session_id": "s_space"})
    service.record_delivery(app["id"], action["id"], {"session_id": "s_space"})
    # Access to the session lost since: its state stays private.
    hidden.add("s_space")
    assert status(service, app, action["id"]) == ("interrupted", "session_unavailable")


def test_progress_of_another_viewers_action_is_its_ledger_state(
    spaces: Fixture, clock: dict
) -> None:
    conversations = FakeConversations()
    conversations.add("s_space", status="running", updated=NOW)
    owner = progress_service(spaces, conversations)
    app = publish_actions_board(owner)
    owner.set_space_session(app["id"], {"session_id": "s_space"})
    action_id = request_and_deliver(owner, app, "c1")
    spaces.access.share(app, 2, EDIT)
    teammate = progress_service(spaces, conversations, actor=2)

    assert status(teammate, app, action_id) == ("queued", None)
    # Without IDs each viewer gets the actions they are following.
    assert [item["id"] for item in owner.action_progress(app["id"], [])["items"]] == [action_id]
    assert teammate.action_progress(app["id"], [])["items"] == []
    with pytest.raises(InvalidInput):
        owner.action_progress(app["id"], ["a"] * 21)


def test_independent_sessions_and_background_work_keep_an_action_running(
    spaces: Fixture, clock: dict
) -> None:
    conversations = FakeConversations()
    conversations.add("s_space", family="f_space")
    service = progress_service(spaces, conversations)
    app = publish_actions_board(service)
    service.set_space_session(app["id"], {"session_id": "s_space"})
    action_id = request_and_deliver(service, app, "c1")

    # An independent worker has no parent link, only the label naming the session that started it.
    conversations.add(
        "s_independent",
        created=NOW + 2,
        status="running",
        updated=NOW + 9,
        seen=None,
        labels={"omnigent.created_by_session_id": "s_space"},
        family="f_space",
    )
    conversations.set("s_space", status="idle", updated=NOW + 3)
    assert status(service, app, action_id) == ("running", None)
    item = service.action_progress(app["id"], [action_id])["items"][0]
    assert item["session_ids"] == ["s_space", "s_independent"]

    # A shell the session left running between turns is still the action's work.
    conversations.set("s_independent", status="idle", updated=NOW + 20)
    conversations.set("s_space", background_work_running=True, updated=NOW + 21)
    assert status(service, app, action_id) == ("running", None)
    conversations.set("s_space", background_work_running=False, updated=NOW + 40)
    assert status(service, app, action_id) == ("finished_unreported", None)


def test_progress_rules_without_the_store():
    sessions = {
        "s_space": SessionState(
            "s_space", NOW - 600, NOW + 50, None, "s_space", "idle", True, False, 0, None
        ),
        "s_late": SessionState(
            "s_late", NOW + 40, NOW + 45, "s_space", "s_space", "running", True, False, 0, None
        ),
    }
    progress = derive_ledger_progress(
        [
            ("a1", {"state": "running"}, Delivery("s_space", NOW)),
            ("a2", {"state": "running"}, Delivery("s_space", NOW + 30)),
        ],
        sessions=sessions,
        now=NOW + 60,
    )
    # A child started after the space session took up the second action belongs to it.
    assert progress["a1"].status == "finished_unreported"
    assert progress["a2"].status == "running"
    # While the second action still waits its turn, a child started meanwhile may be the
    # first one's worker, so the first stays running.
    waiting = derive_ledger_progress(
        [
            ("a1", {"state": "running"}, Delivery("s_space", NOW)),
            ("a2", {"state": "queued"}, Delivery("s_space", NOW + 30)),
        ],
        sessions=sessions,
        now=NOW + 60,
    )
    assert waiting["a1"].status == "running"
    # Deliveries in the same second keep the order they were made in.
    same_second = derive_ledger_progress(
        [
            ("b", {"state": "running"}, Delivery("s_space", NOW + 30, sequence=2)),
            ("a", {"state": "running"}, Delivery("s_space", NOW + 30, sequence=1)),
        ],
        sessions=sessions,
        now=NOW + 60,
    )
    assert same_second["a"].status == "finished_unreported"
    assert same_second["b"].status == "running"
    # When not every session that could do the work was read, the work is not called done.
    partial = progress_module.SessionStates(
        {
            **sessions,
            "s_late": SessionState(
                "s_late", NOW + 40, NOW + 45, "s_space", "s_space", "idle", True, False, 0, None
            ),
        }
    )
    partial.complete = False
    unsure = derive_ledger_progress(
        [("a1", {"state": "running"}, Delivery("s_space", NOW))], sessions=partial, now=NOW + 60
    )
    assert unsure["a1"] == progress_module.ActionProgress(
        "running", "sessions_not_all_read", ("s_space", "s_late")
    )
    # A session reported running that has been silent past the limit no longer holds the action.
    silent = {
        **sessions,
        "s_late": SessionState(
            "s_late", NOW + 40, NOW + 45, "s_space", "s_space", "running", True, False, 0, None
        ),
    }
    later = derive_ledger_progress(
        [("a2", {"state": "queued"}, Delivery("s_space", NOW + 30))],
        sessions=silent,
        now=NOW + 45 + progress_module.SILENT_RUNNING_LIMIT_S,
    )
    assert later["a2"] == progress_module.ActionProgress(
        "interrupted", "no_activity", ("s_space", "s_late")
    )

    # Variants of one space session and its native sub-agent, delivered at NOW.
    space = SessionState(
        id="s_space",
        created_at=NOW - 600,
        updated_at=NOW + 1,
        parent_id=None,
        root_id="s_space",
        status="running",
        runner_online=False,
        background_work=False,
        pending_inputs=0,
        error_code=None,
    )
    native = SessionState(
        id="s_native",
        created_at=NOW + 1,
        updated_at=NOW + 2,
        parent_id="s_space",
        root_id="s_space",
        status="running",
        runner_online=False,
        background_work=False,
        pending_inputs=0,
        error_code=None,
        runner_owner_id="s_space",
    )

    def progress_for(
        owner: SessionState,
        worker: SessionState,
        *,
        assigned: bool = False,
        at: int = NOW + 3,
        complete: bool = True,
    ) -> progress_module.ActionProgress:
        states = progress_module.SessionStates({"s_space": owner, "s_native": worker})
        states.complete = complete
        value = {"state": "queued", "session_id": "s_native"} if assigned else {"state": "queued"}
        return derive_progress(
            value,
            Delivery("s_space", NOW),
            sessions=states,
            earlier_open=False,
            next_delivered_at=None,
            now=at,
        )

    both = ("s_space", "s_native")
    # A stale running mirror cannot hide its owner's failure, assigned or not; the owner explains
    # the failure without changing worker session IDs.
    failed_parent = replace(space, status="failed", error_code="runner_failed_to_start")
    assert progress_for(failed_parent, native) == progress_module.ActionProgress(
        "interrupted", "runner_failed_to_start", both
    )
    assert progress_for(failed_parent, native, assigned=True) == progress_module.ActionProgress(
        "interrupted", "runner_failed_to_start", ("s_native",)
    )

    # A failure from before the delivery leaves the start grace in place until it runs out.
    old_failure = replace(
        space, updated_at=NOW - 1, status="failed", error_code="previous_failure"
    )
    after_grace = NOW + progress_module.RUNNER_START_GRACE_S + 1
    assert progress_for(old_failure, native).status == "queued"
    assert progress_for(old_failure, native, assigned=True) == progress_module.ActionProgress(
        "queued", None, ("s_native",)
    )
    assert progress_for(old_failure, native, at=after_grace) == progress_module.ActionProgress(
        "interrupted", "runner_offline", both
    )
    assert progress_for(
        old_failure, native, assigned=True, at=after_grace
    ) == progress_module.ActionProgress("interrupted", "runner_offline", ("s_native",))

    # A failed child does not end the action while its root still works: the root wakes up.
    failed_child = replace(native, status="failed", error_code="child_failed")
    assert progress_for(space, failed_child) == progress_module.ActionProgress(
        "queued", None, both
    )
    reconnected = replace(space, runner_online=True)
    assert progress_for(reconnected, failed_child, at=NOW + 10).status == "running"
    # The owner is loaded only to explain a failure; it does not keep a failed assigned worker's
    # action open.
    assert progress_for(space, failed_child, assigned=True) == progress_module.ActionProgress(
        "interrupted", "child_failed", ("s_native",)
    )
    # Under an idle root the child's failure ends the action, even with sessions left unread.
    idle_space = replace(space, status="idle")
    assert progress_for(
        idle_space, failed_child, complete=False
    ) == progress_module.ActionProgress("interrupted", "child_failed", both)


def test_a_deleted_or_archived_space_session_is_no_longer_the_space_session(
    spaces: Fixture, clock: dict
) -> None:
    conversations = FakeConversations()
    service = progress_service(spaces, conversations)
    app = publish_actions_board(service)
    conversations.add("s_space")
    service.set_space_session(app["id"], {"session_id": "s_space"})
    assert service.get_space_session(app["id"])["session_id"] == "s_space"

    conversations.set("s_space", archived=True)
    assert service.get_space_session(app["id"])["session_id"] is None
    conversations.rows.pop("s_space")
    assert service.get_space_session(app["id"])["session_id"] is None

    # The next session started from the space takes its place.
    conversations.add("s_next")
    service.set_space_session(app["id"], {"session_id": "s_next"})
    assert service.get_space_session(app["id"])["session_id"] == "s_next"


def test_the_space_session_status_follows_the_session_and_its_children(
    spaces: Fixture, clock: dict
) -> None:
    conversations = FakeConversations()
    service = progress_service(spaces, conversations)
    app = publish_actions_board(service)
    assert service.space_session_status(app["id"]) == {
        "session_id": None,
        "status": "none",
        "reason": None,
    }

    conversations.add("s_space", status="running", updated=NOW)
    service.set_space_session(app["id"], {"session_id": "s_space"})
    assert service.space_session_status(app["id"])["status"] == "running"
    conversations.set("s_space", status="idle", updated=NOW + 5)
    conversations.add(
        "s_child",
        parent="s_space",
        created=NOW + 2,
        status="waiting",
        updated=NOW + 6,
        pending=1,
        seen=None,
    )
    assert service.space_session_status(app["id"])["status"] == "needs_input"
    conversations.set("s_child", status="idle", updated=NOW + 9)
    assert service.space_session_status(app["id"]) == {
        "session_id": "s_space",
        "status": "idle",
        "reason": None,
    }
    conversations.set("s_space", status="running", seen=NOW - 600)
    assert service.space_session_status(app["id"])["status"] == "interrupted"


def test_the_space_session_status_is_unknown_when_its_tree_was_not_all_read(
    spaces: Fixture, clock: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(progress_module, "MAX_CHILD_SESSIONS", 2)
    conversations = FakeConversations()
    service = progress_service(spaces, conversations)
    app = publish_actions_board(service)
    conversations.add("s_space", status="idle", updated=NOW)
    service.set_space_session(app["id"], {"session_id": "s_space"})
    # An older, running child past the listing limit; the newer children read are idle.
    conversations.add(
        "s_old", parent="s_space", created=NOW + 1, status="running", updated=NOW + 2
    )
    for n in range(3):
        conversations.add(f"s_new{n}", parent="s_space", created=NOW + 10 + n, updated=NOW + 12)
    clock["now"] = NOW + 30
    assert service.space_session_status(app["id"]) == {
        "session_id": "s_space",
        "status": "unknown",
        "reason": "sessions_not_all_read",
    }


def test_the_space_session_status_ignores_the_owners_other_sessions(
    spaces: Fixture, clock: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A viewer with many other sessions still gets an answer.
    conversations = FakeConversations()
    service = progress_service(spaces, conversations)
    app = publish_actions_board(service)
    conversations.add("s_space", status="idle", updated=NOW)
    for n in range(4):
        conversations.add(f"s_other{n}", created=NOW + n, updated=NOW + n)
    service.set_space_session(app["id"], {"session_id": "s_space"})
    clock["now"] = NOW + 30
    assert service.space_session_status(app["id"])["status"] == "idle"


def test_the_reader_follows_a_real_conversation_store(db_uri: str, clock: dict) -> None:
    from omnigent._wrapper_labels import WRAPPER_LABEL_KEY
    from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore

    store = SqlAlchemyConversationStore(db_uri)
    parent = store.create_conversation(title="Space session", runner_id="runner_1")
    child = store.create_conversation(title="Worker", parent_conversation_id=parent.id)
    native_child = store.create_conversation(
        title="Native worker",
        kind="sub_agent",
        parent_conversation_id=parent.id,
        runner_id="runner_old",
        labels={WRAPPER_LABEL_KEY: "claude-code-native-ui-subagent"},
    )
    # A session it started on its own: in its family, labelled with its creator.
    independent = store.create_conversation(
        title="Independent worker",
        host_id="a" * 32,
        workspace="/work",
        labels={"omnigent.created_by_session_id": parent.id},
    )
    store.add_new_sibling(parent.id, independent.id, user_id=None, move_existing=True)
    store.create_conversation(title="Someone else's work")
    listings: list[dict] = []
    real_list = store.list_conversations

    def list_conversations(**kwargs):
        listings.append(kwargs)
        return real_list(**kwargs)

    store.list_conversations = list_conversations  # type: ignore[method-assign]
    reader = SessionStateReader(store, lambda _session_id: True, user_id="viewer@example.com")

    # The session rows already carry the heartbeat and bindings on each poll. The native child's
    # old runner stamp is stale; its parent session's current runner owns its liveness.
    store.touch_runner_liveness(["runner_1"], clock["now"])
    store.touch_runner_liveness(["runner_old"], clock["now"] - 3600)
    with patch.object(
        store, "get_session_connectivity", wraps=store.get_session_connectivity
    ) as connectivity:
        states = reader.read([parent.id])
        store.clear_runner_liveness("runner_1")
        disconnected = reader.read([parent.id])
    connectivity.assert_not_called()
    assert set(states) == {parent.id, child.id, native_child.id, independent.id}
    assert states[child.id].parent_id == parent.id
    assert states[parent.id].runner_online
    assert states[child.id].runner_online
    assert states[native_child.id].runner_online
    assert states[native_child.id].runner_owner_id == parent.id
    assert not states[independent.id].runner_online
    assert not disconnected[parent.id].runner_online
    assert not disconnected[child.id].runner_online
    assert not disconnected[native_child.id].runner_online
    # Bounded reads only: trees through the root index (list_spawn_tree reads it in id order),
    # never a workspace-wide or per-owner listing, which scan the session history.
    assert listings
    assert all(
        call.get("root_conversation_id") is not None and call.get("sort_by") == "id"
        for call in listings
    )
    assert states[parent.id].status == "idle"
    assert reader.available(parent.id)
    store.update_conversation(parent.id, archived=True)
    assert not reader.available(parent.id)
    assert not SessionStateReader(store, lambda _session_id: False).available(child.id)
    assert not reader.available("0" * 32)

    # The bounded tree page is ordered by ID, so an explicitly requested nested worker can be
    # present even when its intermediate parent is outside the page.
    nested_now = int(time.time())
    clock["now"] = nested_now
    nested_root = store.create_conversation(
        title="Nested space", conversation_id="e" * 32, runner_id="runner_nested_current"
    )
    intermediate = store.create_conversation(
        title="Intermediate worker",
        kind="sub_agent",
        parent_conversation_id=nested_root.id,
        runner_id="runner_nested_old",
        conversation_id="f" * 32,
    )
    nested_worker = store.create_conversation(
        title="Nested native worker",
        kind="sub_agent",
        parent_conversation_id=intermediate.id,
        runner_id="runner_nested_old",
        labels={WRAPPER_LABEL_KEY: "claude-code-native-ui-subagent"},
        conversation_id="d" * 32,
    )
    for number in range(progress_module.MAX_CHILD_SESSIONS + 20):
        store.create_conversation(
            title=f"Bounded filler {number}",
            parent_conversation_id=nested_root.id,
            conversation_id=f"{number:032x}",
        )
    store.touch_runner_liveness(["runner_nested_current"], nested_now)
    store.touch_runner_liveness(["runner_nested_old"], nested_now - 3600)
    store.set_session_live_status(nested_worker.id, "running")

    page = store.list_spawn_tree(nested_root.id, limit=progress_module.MAX_CHILD_SESSIONS)
    page_ids = {conversation.id for conversation in page.data}
    assert page.has_more
    assert intermediate.id not in page_ids and nested_worker.id not in page_ids

    nested_states = reader.read([nested_root.id, nested_worker.id])
    assert not nested_states.complete
    assert intermediate.id not in nested_states
    assert nested_worker.id in nested_states

    worker_value = {"state": "running", "session_id": nested_worker.id}
    worker_delivery = Delivery(nested_root.id, nested_now - 1000)
    before_incomplete_deadline = derive_progress(
        worker_value,
        worker_delivery,
        sessions=nested_states,
        earlier_open=False,
        next_delivered_at=None,
        now=worker_delivery.delivered_at + progress_module.SILENT_RUNNING_LIMIT_S - 1,
    )
    assert before_incomplete_deadline.status == "running"
    after_incomplete_deadline = derive_progress(
        worker_value,
        worker_delivery,
        sessions=nested_states,
        earlier_open=False,
        next_delivered_at=None,
        now=worker_delivery.delivered_at + progress_module.SILENT_RUNNING_LIMIT_S + 1,
    )
    assert after_incomplete_deadline == progress_module.ActionProgress(
        "interrupted", "runner_offline", (nested_worker.id,)
    )
    assert before_incomplete_deadline.reason == "sessions_not_all_read"
    assert nested_states[nested_worker.id].runner_owner_id is None
    assert not nested_states[nested_worker.id].runner_online

    # A restart whose new runner failed to start the harness: the runner stays connected, but
    # the native child that ran on the old runner was never started again there.
    restart_now = int(time.time())
    clock["now"] = restart_now
    failed_restart = store.create_conversation(title="Failed restart", runner_id="runner_new")
    stale_mirror = store.create_conversation(
        title="Old native worker",
        kind="sub_agent",
        parent_conversation_id=failed_restart.id,
        runner_id="runner_dead",
        labels={WRAPPER_LABEL_KEY: "claude-code-native-ui-subagent"},
    )
    # Control: the owner's turn failed, but its native child still runs on the same runner. The
    # child is bound after the heartbeat, so only the shared runner's owner evidence is fresh.
    failed_turn = store.create_conversation(title="Failed turn", runner_id="runner_shared")
    store.touch_runner_liveness(["runner_new", "runner_shared"], restart_now)
    store.touch_runner_liveness(["runner_dead"], restart_now - 3600)
    shared_mirror = store.create_conversation(
        title="Background native worker",
        kind="sub_agent",
        parent_conversation_id=failed_turn.id,
        runner_id="runner_shared",
        labels={WRAPPER_LABEL_KEY: "claude-code-native-ui-subagent"},
    )
    assert store.get_conversation(shared_mirror.id).runner_last_seen is None
    for session_id, status in (
        (failed_restart.id, "failed"),
        (stale_mirror.id, "running"),
        (failed_turn.id, "failed"),
        (shared_mirror.id, "running"),
    ):
        store.set_session_live_status(session_id, status)

    restart_states = reader.read([failed_restart.id, failed_turn.id])
    assert restart_states[stale_mirror.id].runner_owner_id == failed_restart.id
    assert not restart_states[stale_mirror.id].runner_online
    assert restart_states[shared_mirror.id].runner_online

    def progress_of(root_id: str) -> progress_module.ActionProgress:
        return derive_progress(
            {"state": "queued"},
            Delivery(root_id, restart_states[root_id].created_at),
            sessions=restart_states,
            earlier_open=False,
            next_delivered_at=None,
            now=restart_now,
        )

    assert progress_of(failed_restart.id) == progress_module.ActionProgress(
        "interrupted", "session_failed", (failed_restart.id, stale_mirror.id)
    )
    assert progress_of(failed_turn.id).status == "running"

    # The child's own runner is what counts there: fresh evidence from it still reads running.
    store.touch_runner_liveness(["runner_dead"], restart_now)
    restart_states = reader.read([failed_restart.id, failed_turn.id])
    assert restart_states[stale_mirror.id].runner_online
    assert progress_of(failed_restart.id).status == "running"

    # A worker that settled before its owner failed finished its part: the later failure is not
    # this action's.
    settled_root = store.create_conversation(title="Settled space", runner_id="runner_settled")
    settled_worker = store.create_conversation(
        title="Settled native worker",
        kind="sub_agent",
        parent_conversation_id=settled_root.id,
        runner_id="runner_settled",
        labels={WRAPPER_LABEL_KEY: "claude-code-native-ui-subagent"},
    )
    settled_now = int(time.time())
    clock["now"] = settled_now
    store.touch_runner_liveness(["runner_settled"], settled_now)
    store.set_session_live_status(settled_worker.id, "idle")
    store.set_session_live_status(settled_root.id, "failed")
    settled_states = reader.read([settled_root.id, settled_worker.id])
    assert settled_states[settled_worker.id].runner_owner_id == settled_root.id
    settled_delivered_at = settled_states[settled_worker.id].updated_at - 5
    assert settled_states[settled_root.id].updated_at >= settled_delivered_at
    settled = derive_progress(
        {"state": "running", "session_id": settled_worker.id},
        Delivery(settled_root.id, settled_delivered_at),
        sessions=settled_states,
        earlier_open=False,
        next_delivered_at=None,
        now=settled_now,
    )
    assert settled == progress_module.ActionProgress(
        "finished_unreported", None, (settled_worker.id,)
    )

    # Ownership follows every native hop up to the live root, not just the immediate parent.
    hops_now = int(time.time())
    clock["now"] = hops_now
    hops_root = store.create_conversation(title="Multi-hop space", runner_id="runner_hops_live")
    native_hop = store.create_conversation(
        title="Native hop",
        kind="sub_agent",
        parent_conversation_id=hops_root.id,
        runner_id="runner_hops_old",
        labels={WRAPPER_LABEL_KEY: "claude-code-native-ui-subagent"},
    )
    native_grandchild = store.create_conversation(
        title="Native grandchild",
        kind="sub_agent",
        parent_conversation_id=native_hop.id,
        runner_id="runner_hops_old",
        labels={WRAPPER_LABEL_KEY: "claude-code-native-ui-subagent"},
    )
    store.touch_runner_liveness(["runner_hops_live"], hops_now)
    store.touch_runner_liveness(["runner_hops_old"], hops_now - 3600)
    store.set_session_live_status(native_grandchild.id, "running")
    hops_states = reader.read([hops_root.id])
    assert hops_states[native_hop.id].runner_owner_id == hops_root.id
    assert hops_states[native_grandchild.id].runner_owner_id == hops_root.id
    assert hops_states[native_grandchild.id].runner_online
    hops_progress = derive_progress(
        {"state": "queued"},
        Delivery(hops_root.id, hops_states[hops_root.id].created_at),
        sessions=hops_states,
        earlier_open=False,
        next_delivered_at=None,
        now=hops_now,
    )
    assert hops_progress.status == "running"

    # The owner is a parent-linked child on its own runner, which stopped reporting after a
    # rebind: the mirror under it is offline, whatever the root's heartbeat says.
    bound_now = int(time.time())
    clock["now"] = bound_now
    bound_root = store.create_conversation(title="Idle space", runner_id="runner_bound_root")
    bound_owner = store.create_conversation(
        title="Child on its own runner",
        parent_conversation_id=bound_root.id,
        runner_id="runner_bound_owner",
    )
    bound_mirror = store.create_conversation(
        title="Mirror under that child",
        kind="sub_agent",
        parent_conversation_id=bound_owner.id,
        runner_id="runner_bound_old",
        labels={WRAPPER_LABEL_KEY: "claude-code-native-ui-subagent"},
    )
    store.touch_runner_liveness(["runner_bound_root"], bound_now)
    store.touch_runner_liveness(["runner_bound_old"], bound_now - 3600)
    store.set_session_live_status(bound_mirror.id, "running")
    bound_states = reader.read([bound_root.id, bound_mirror.id])
    assert bound_states[bound_mirror.id].runner_owner_id == bound_owner.id
    assert bound_states[bound_root.id].runner_online
    assert not bound_states[bound_mirror.id].runner_online
    bound_delivered_at = bound_states[bound_mirror.id].created_at
    clock["now"] = bound_delivered_at + progress_module.RUNNER_START_GRACE_S + 1
    bound_progress = derive_progress(
        {"state": "running", "session_id": bound_mirror.id},
        Delivery(bound_root.id, bound_delivered_at),
        sessions=bound_states,
        earlier_open=False,
        next_delivered_at=None,
        now=clock["now"],
    )
    assert bound_progress == progress_module.ActionProgress(
        "interrupted", "runner_offline", (bound_mirror.id,)
    )


@pytest.mark.parametrize("many_sessions", [False, True], ids=["few", "many_sessions"])
def test_a_space_session_that_fails_on_delivery_reports_its_failure_at_once(
    spaces: Fixture, clock: dict, monkeypatch: pytest.MonkeyPatch, many_sessions: bool
) -> None:
    conversations = FakeConversations()
    conversations.add("s_space", seen=None)
    if many_sessions:
        # Many sessions, none related: the space session's own failure is known and says
        # what happened.
        for n in range(4):
            conversations.add(f"s_other{n}", created=NOW - 900 + n, updated=NOW - 900 + n)
    service = progress_service(spaces, conversations)
    app = publish_actions_board(service)
    service.set_space_session(app["id"], {"session_id": "s_space"})
    action_id = request_and_deliver(service, app, "c1")

    # The runner failed to start in the same second the message was posted.
    conversations.set(
        "s_space",
        status="failed",
        updated=NOW,
        labels={
            "omnigent.last_task_error_code": "runner_failed_to_start",
            "omnigent.last_task_error_message": "The runner could not start.",
        },
    )
    assert status(service, app, action_id) == ("interrupted", "runner_failed_to_start")
    conversations.set("s_space", labels={})
    assert status(service, app, action_id) == ("interrupted", "session_failed")
    # Asking again starts a fresh request instead of joining the failed one.
    again = service.request_action(
        app["id"], {"action": "run_card", "params": {"cardId": "c1"}, "operation_id": "again"}
    )
    assert again["merged"] is False and again["id"] != action_id


def test_a_repeat_of_an_undelivered_action_says_it_was_never_delivered(
    spaces: Fixture, clock: dict
) -> None:
    conversations = FakeConversations()
    conversations.add("s_space")
    service = progress_service(spaces, conversations)
    app = publish_actions_board(service)
    params = {"cardId": "c1"}
    first = service.request_action(
        app["id"], {"action": "run_card", "params": params, "operation_id": "r1"}
    )
    assert first["merged"] is False and first["delivered"] is False
    # The viewer left the New session it opened; asking again joins the open request and
    # says it still needs handing to a session.
    repeat = service.request_action(
        app["id"], {"action": "run_card", "params": params, "operation_id": "r2"}
    )
    assert (repeat["id"], repeat["merged"], repeat["delivered"]) == (first["id"], True, False)

    service.set_space_session(app["id"], {"session_id": "s_space"})
    service.record_delivery(app["id"], first["id"], {"session_id": "s_space"})
    delivered = service.request_action(
        app["id"], {"action": "run_card", "params": params, "operation_id": "r3"}
    )
    assert (delivered["id"], delivered["merged"], delivered["delivered"]) == (
        first["id"],
        True,
        True,
    )
    # The viewer can also cancel an action that waits.
    cancelled = service.update_action(
        app["id"],
        {
            "id": first["id"],
            "if_version": delivered["version"],
            "operation_id": "cancel-1",
            "state": "cancelled",
        },
    )
    assert cancelled["value"]["state"] == "cancelled"
    fresh = service.request_action(
        app["id"], {"action": "run_card", "params": params, "operation_id": "r4"}
    )
    assert fresh["merged"] is False and fresh["id"] != first["id"]


def test_routine_action_delivery_never_runs_out_of_viewer_state(
    spaces: Fixture, clock: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Segments of two revisions; the viewer's record is rewritten twice per action.
    monkeypatch.setattr(
        service_module,
        "_STATE_STORE_LIMITS",
        StoreLimits(max_revisions_per_record=10_000, revisions_per_segment=2),
    )
    conversations = FakeConversations()
    conversations.add("s_space")
    service = progress_service(spaces, conversations)
    app = publish_actions_board(service)
    service.set_space_session(app["id"], {"session_id": "s_space"})
    for n in range(6):
        request_and_deliver(service, app, f"c{n}")
    assert len(service.list_actions(app["id"])["items"]) == 6


@pytest.mark.parametrize("length", [123, 124, 128])
def test_an_action_with_an_operation_id_at_the_length_limit_is_tracked_and_delivered_once(
    spaces: Fixture, clock: dict, length: int
) -> None:
    conversations = FakeConversations()
    conversations.add("s_space")
    service = progress_service(spaces, conversations)
    app = publish_actions_board(service)
    service.set_space_session(app["id"], {"session_id": "s_space"})
    request = {
        "action": "run_card",
        "params": {"cardId": "c1"},
        "operation_id": "r" + "x" * (length - 1),
    }

    action = service.request_action(app["id"], request)
    assert action["delivered"] is False
    service.record_delivery(app["id"], action["id"], {"session_id": "s_space"})
    assert status(service, app, action["id"]) == ("queued", None)

    replay = service.request_action(app["id"], request)
    assert replay["id"] == action["id"]
    assert replay["delivered"] is True
    assert [item["id"] for item in service.list_actions(app["id"])["items"]] == [action["id"]]
