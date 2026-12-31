"""Contract tests for Factory ticket condition evaluation."""

from typing import Any, cast

import pytest

from omnigent.factory.beta.waits import evaluate_wait
from tests.factory.test_board_scan import scan_board  # noqa: F401
from tests.server.conftest import mock_llm, runtime_init  # noqa: F401
from tests.server.test_factory_beta import make  # noqa: F401


@pytest.mark.parametrize(
    ("kind", "status", "expected"),
    [
        ("pr_merged", {"state": "MERGED"}, "satisfied"),
        ("pr_merged", {"state": "CLOSED"}, "failed"),
        ("pr_merged", {"state": "OPEN", "labels": ["merge-queue:kicked"]}, "failed"),
        ("pr_closed", {"state": "MERGED"}, "satisfied"),
        ("pr_closed", {"state": "CLOSED"}, "satisfied"),
        ("pr_checks_settled", {"state": "CLOSED"}, "satisfied"),
        (
            "pr_checks_settled",
            {
                "checks_supported": True,
                "checks": {"total": 2, "pending": 0, "failing": 0, "partial": False},
            },
            "satisfied",
        ),
        (
            "pr_checks_settled",
            {
                "checks_supported": True,
                "checks": {"total": 2, "pending": 0, "failing": 1, "partial": False},
            },
            "failed",
        ),
        (
            "pr_checks_settled",
            {
                "checks_supported": True,
                "checks": {"total": 2, "pending": 1, "failing": 0, "partial": False},
            },
            None,
        ),
        (
            "pr_checks_settled",
            {
                "checks_supported": True,
                "checks": {"total": 2, "pending": 0, "failing": 0, "partial": True},
            },
            None,
        ),
    ],
)
def test_pr_conditions_and_privacy(kind, status, expected):
    """Private PR outcomes never reach shared ticket reminders, even when observable."""
    wait = {"kind": kind}
    result = evaluate_wait(wait, now=0, pr_status={**status, "public": True})
    assert (result[0] if result else None) == expected
    for public in (False, None):
        assert evaluate_wait(wait, now=0, pr_status={**status, "public": public}) is None
        assert evaluate_wait(
            {**wait, "deadline_at": 1}, now=1, pr_status={**status, "public": public}
        ) == (
            "deadline",
            "Wait deadline reached.",
        )


@pytest.mark.parametrize("outcome", ["done", "cancelled"])
def test_ticket_and_ask_conditions(outcome):
    """Ticket completion preserves cancellation and open asks hold their wait."""
    stage = {"is_complete": True, "outcome": outcome}
    result = evaluate_wait({"kind": "ticket_done"}, now=0, target_ticket={}, target_stage=stage)
    assert result is not None and result[0] == "satisfied" and outcome in result[1]
    wait = {"kind": "ask_answered"}
    assert evaluate_wait(wait, now=0, target_ticket={"labels": [{"key": "needs-human"}]}) is None
    assert evaluate_wait(wait, now=0, target_ticket={"labels": []}) == (
        "satisfied",
        "Target ticket has no open human ask.",
    )


def test_deadline_including_fallback():
    """A deadline triggers only when its epoch is reached, including on other conditions."""
    for kind in ("deadline", "pr_merged", "ticket_done", "ask_answered"):
        wait = {"kind": kind, "deadline_at": 10}
        assert evaluate_wait(wait, now=9) is None
        assert evaluate_wait(wait, now=10) == ("deadline", "Wait deadline reached.")


def test_wait_lifecycle_and_duplicate_guard(store, project):
    """Real storage refuses duplicates and a fired wait cannot fire again."""
    from omnigent.factory.beta.store import BetaStoreError
    from omnigent.factory.beta.waits import ConditionWaits

    waits = ConditionWaits(store, project)
    ticket = "a" * 32
    wait = waits.create(ticket, "deadline", deadline_at=10)
    with pytest.raises(BetaStoreError, match="open wait"):
        waits.create(ticket, "deadline", deadline_at=11)
    due = waits.mark_due(wait["id"], outcome="deadline", summary="expired", now=10)
    assert due is not None and due["status"] == "due"
    assert waits.mark_due(wait["id"], outcome="deadline", summary="expired", now=10) is None
    with pytest.raises(BetaStoreError, match="reason"):
        waits.drop(wait["id"], reason="  ")
    dropped = waits.drop(wait["id"], reason="No longer needed")
    assert dropped is not None and dropped["status"] == "dropped"
    assert waits.create(ticket, "deadline", deadline_at=11)["status"] == "waiting"


@pytest.mark.asyncio
async def test_pr_metadata_is_explicit_and_bounded():
    """Authenticated private PRs stay private, and label payloads are bounded."""
    from omnigent.server.github_pr_status import _read_status

    async def fetch(_path):
        return {
            "state": "closed",
            "base": {"repo": {"private": True}},
            "labels": [{"name": str(i)} for i in range(80)] + [None, {"name": 1}],
        }

    result = await _read_status("https://github.com/example/project/pull/1", fetch, checks=False)
    assert result is not None
    assert result["public"] is False
    assert result["labels"] == [str(i) for i in range(50)]
    with_checks = await _read_status(
        "https://github.com/example/project/pull/1", fetch, include_metadata=True
    )
    assert with_checks is not None and with_checks["public"] is False


def test_secrets_are_refused_before_storage(store, project):
    """Secrets in all user-controlled wait text fail closed before they can be stored."""
    from omnigent.factory.beta.store import BetaStoreError
    from omnigent.factory.beta.waits import ConditionWaits

    waits = ConditionWaits(store, project)
    secret = "gh" + "p_" + "A" * 20
    for field in ("title", "detail"):
        with pytest.raises(BetaStoreError, match="secret"):
            waits.create("a" * 32, "deadline", deadline_at=10, **{field: secret})
    wait = waits.create("a" * 32, "deadline", deadline_at=10)
    with pytest.raises(BetaStoreError, match="secret"):
        waits.resolve(wait["id"], reason=secret)
    with pytest.raises(BetaStoreError, match="secret"):
        waits.drop(wait["id"], reason=secret)
    found = waits.get(wait["id"])
    assert found is not None and found["status"] == "waiting"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("condition", "state", "labels", "private", "checks", "expected"),
    [
        ("pr_merged", "merged", [], False, "success", "satisfied"),
        ("pr_merged", "closed", [], False, "success", "failed"),
        ("pr_merged", "open", ["merge-queue:kicked"], False, "success", "failed"),
        ("pr_checks_settled", "open", [], False, "success", "satisfied"),
        ("pr_checks_settled", "open", [], False, "failure", "failed"),
        ("pr_merged", "merged", [], True, "success", None),
    ],
)
async def test_scanner_pr_waits(scan_board, condition, state, labels, private, checks, expected):  # noqa: F811
    """The scanner wakes once from public PR state and never discloses private state."""
    import httpx

    from omnigent.factory.beta.waits import ConditionWaits
    from tests.factory.test_board_scan import _in_review, _reminders, _scanner

    board, clock = scan_board
    project = board.project()
    role = board.role(project, "Engineer")
    ticket = _in_review(board, project, role, [])
    url = "https://github.com/example/project/pull/12"
    wait = ConditionWaits(board.factory.beta, project.id).create(
        ticket["id"], condition, target_ref=url
    )

    def github(request):
        path = request.url.path
        if path.endswith("check-runs"):
            return httpx.Response(
                200,
                json={
                    "total_count": 1,
                    "check_runs": [{"status": "completed", "conclusion": checks}],
                },
            )
        if path.endswith("status"):
            return httpx.Response(200, json={"statuses": []})
        return httpx.Response(
            200,
            json={
                "state": "open" if state == "open" else "closed",
                "merged_at": "2026-01-01T00:00:00Z" if state == "merged" else None,
                "head": {"sha": "a" * 40},
                "base": {"repo": {"private": private}},
                "labels": [{"name": label} for label in labels],
            },
        )

    board.worker = _scanner(board, clock, cast(Any, github))
    await board.worker._board_scan.maybe_scan(leased=False)
    reminders = _reminders(board, project, ticket)
    stored = ConditionWaits(board.factory.beta, project.id).get(wait["id"])
    assert stored is not None
    assert stored["status"] == ("due" if expected else "waiting")
    assert len(reminders) == (1 if expected else 0)
    if expected:
        assert expected in reminders[0].payload["text"]
        if checks == "failure":
            assert "1" in reminders[0].payload["text"]
        clock.now += 61
        await board.worker._board_scan.maybe_scan(leased=False)
        assert len(_reminders(board, project, ticket)) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("condition", ["ticket_done", "ask_answered", "fallback"])
async def test_scanner_ticket_conditions(scan_board, condition):  # noqa: F811
    """Ticket and deadline conditions deliver once through real board storage."""
    from omnigent.factory import tickets
    from omnigent.factory.beta.waits import ConditionWaits
    from tests.factory.test_board_scan import _GitHub, _in_review, _reminders, _scanner

    board, clock = scan_board
    project = board.project()
    role = board.role(project, "Engineer")
    ticket = _in_review(board, project, role, [])
    service = ConditionWaits(board.factory.beta, project.id)
    if condition == "ticket_done":
        target = _in_review(board, project, role, [])
        tickets.update_ticket(board.factory, board.person(project), target["id"], stage_id="done")
        wait = service.create(ticket["id"], condition, target_ref=target["id"])
    elif condition == "ask_answered":
        wait = service.create(ticket["id"], condition)
    else:
        wait = service.create(
            ticket["id"],
            "pr_merged",
            target_ref="https://github.com/example/project/pull/1",
            deadline_at=int(clock()),
        )
    board.worker = _scanner(board, clock, _GitHub({1: "hidden"}))
    await board.worker._board_scan.maybe_scan(leased=False)
    reminders = _reminders(board, project, ticket)
    assert len(reminders) == 1
    assert ("deadline" if condition == "fallback" else "satisfied") in reminders[0].payload["text"]
    stored = service.get(wait["id"])
    assert stored is not None and stored["status"] == "due"


@pytest.mark.asyncio
async def test_wait_http_authority_and_project_isolation(make, db_uri):  # noqa: F811
    """HTTP wait writes respect project access and reject tickets from another project."""
    from omnigent.factory.share_provider import SqlProjectShareProvider
    from omnigent.server.auth import LEVEL_EDIT, LEVEL_READ
    from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore
    from tests.server.test_factory_beta import ALICE, BOB

    app, client, project, _ = await make("factory", opted_in=True, people=True)
    ticket = (await client.post(f"/v1/projects/{project}/tickets", json={"title": "Wait"})).json()
    other = (await client.post("/v1/projects", json={"name": "Other"})).json()["id"]
    app.state.factory.settings.update(other, actor_user_id=ALICE, changes={"enabled": True})
    other_ticket = (
        await client.post(f"/v1/projects/{other}/tickets", json={"title": "Other"})
    ).json()
    path = f"/v1/projects/{project}/waits"
    body = {"ticket_id": ticket["id"], "kind": "deadline", "deadline_at": 100}
    assert (
        await client.post(path, json={**body, "ticket_id": other_ticket["id"]})
    ).status_code == 400
    assert (
        await client.post(
            path,
            json={
                "ticket_id": ticket["id"],
                "kind": "ticket_done",
                "target_ref": other_ticket["id"],
            },
        )
    ).status_code == 400
    created = await client.post(path, json=body)
    assert created.status_code == 200, created.text
    assert created.json()["owner_user_id"] == ALICE
    wait_id = created.json()["id"]
    for operation in ("resolve", "drop"):
        assert (
            await client.post(
                f"{path}/{'f' * 32}/{operation}", json={"reason": "No longer needed"}
            )
        ).status_code == 404
    entity = SqlAlchemyProjectStore(db_uri).get(project, user_id=ALICE)
    shares = SqlProjectShareProvider(db_uri)
    assert entity is not None
    shares.grant(entity, BOB, LEVEL_READ, actor=ALICE)
    bob = {"X-Forwarded-Email": BOB}
    assert (await client.get(path, headers=bob)).status_code == 200
    assert (
        await client.post(f"{path}/{wait_id}/resolve", json={}, headers=bob)
    ).status_code == 403
    shares.grant(entity, BOB, LEVEL_EDIT, actor=ALICE)
    assert (
        await client.post(f"{path}/{wait_id}/drop", json={"reason": "Finished"}, headers=bob)
    ).status_code == 200
    for operation in ("resolve", "drop"):
        assert (
            await client.post(f"{path}/{wait_id}/{operation}", json={"reason": "No longer needed"})
        ).status_code == 404
    assert (await client.post(path, json=body)).status_code == 200
    app.state.factory.settings.update(project, actor_user_id=ALICE, changes={"enabled": False})
    assert (await client.get(path)).status_code == 404


@pytest.mark.asyncio
async def test_wait_tool_authority(make, db_uri):  # noqa: F811
    """Session level caps prevent an agent from modifying waits while permitting reads."""
    from omnigent.server.auth import LEVEL_READ
    from omnigent.server.routes._sessions.common import _TURN_LEVEL_CAP_LABEL
    from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
    from tests.server.test_factory_tools_and_hooks import _rpc

    app, client, project, session_id = await make("factory", opted_in=True)
    from omnigent.factory.beta.waits import ConditionWaits
    from omnigent.stores.conversation_store import PROJECT_IDENTITY_LABEL_KEY

    role = app.state.factory.identities.create_identity(
        project, actor_user_id=None, name="Builder"
    )
    app.state.factory.conversation_store.set_labels(
        session_id, {PROJECT_IDENTITY_LABEL_KEY: role.id}
    )
    assert app.state.factory.identities.set_active_session(
        project, role.id, session_id, expected=None
    )
    ticket = (await client.post(f"/v1/projects/{project}/tickets", json={"title": "Wait"})).json()
    arguments = {"ticket_id": ticket["id"], "kind": "deadline", "deadline_at": 100}
    created = (
        await _rpc(
            client, session_id, "tools/call", {"name": "wait_create", "arguments": arguments}
        )
    ).json()["result"]
    assert not created.get("isError"), created
    waits = ConditionWaits(app.state.factory.beta, project).list_waits(ticket_id=ticket["id"])
    assert len(waits) == 1
    assert waits[0]["owner_session_id"] == session_id
    assert waits[0]["owner_identity_id"] == role.id
    from omnigent.factory.beta.tools import BetaToolCall, _wait_tool

    conversation = app.state.factory.conversation_store.get_conversation(session_id)
    project_entity = app.state.factory.project(project)
    assert conversation is not None and project_entity is not None
    call = BetaToolCall(
        app.state.factory,
        conversation,
        project_entity,
        {"ticket_id": ticket["id"], "kind": "ask_answered"},
        {"run_as": "caller@example.com"},
    )
    _wait_tool("create", call)
    by_kind = {
        wait["kind"]: wait
        for wait in ConditionWaits(app.state.factory.beta, project).list_waits(
            ticket_id=ticket["id"]
        )
    }
    assert by_kind["ask_answered"]["owner_session_id"] == session_id
    assert by_kind["ask_answered"]["owner_identity_id"] == role.id
    assert by_kind["ask_answered"]["owner_user_id"] == "caller@example.com"
    explicit = BetaToolCall(
        app.state.factory,
        conversation,
        project_entity,
        {
            "ticket_id": ticket["id"],
            "kind": "pr_closed",
            "target_ref": "https://github.com/example/project/pull/9",
            "owner_session_id": None,
            "owner_identity_id": None,
            "owner_user_id": None,
        },
        {"run_as": "caller@example.com"},
    )
    _wait_tool("create", explicit)
    waits = ConditionWaits(app.state.factory.beta, project).list_waits(ticket_id=ticket["id"])
    explicit_wait = next(wait for wait in waits if wait["kind"] == "pr_closed")
    assert all(
        explicit_wait[field] is None
        for field in ("owner_session_id", "owner_identity_id", "owner_user_id")
    )
    SqlAlchemyConversationStore(db_uri).set_labels(
        session_id, {_TURN_LEVEL_CAP_LABEL: str(LEVEL_READ)}
    )
    listed = (
        await _rpc(client, session_id, "tools/call", {"name": "wait_list", "arguments": {}})
    ).json()["result"]
    assert not listed.get("isError"), listed
    refused = (
        await _rpc(
            client, session_id, "tools/call", {"name": "wait_create", "arguments": arguments}
        )
    ).json()["result"]
    assert refused.get("isError")


def test_concurrent_duplicate_creation_and_reopen(store, project, monkeypatch):
    """Competing inserts serialize their duplicate check, while a closed wait can reopen."""
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier, Event, Lock

    from omnigent.factory.beta.store import BetaStoreError
    from omnigent.factory.beta.waits import ConditionWaits

    service = ConditionWaits(store, project)
    barrier = Barrier(2)
    attempted = Event()
    first_locked = Event()
    count_lock = Lock()
    count = 0
    write = store._write
    lock_kind = store._lock_kind

    def concurrent_write(operation, callback):
        nonlocal count
        if operation == "put_unique_doc":
            with count_lock:
                count += 1
                second = count == 2
            if second:
                assert first_locked.wait(5)
                attempted.set()
        return write(operation, callback)

    def held_kind_lock(*args):
        lock_kind(*args)
        if not first_locked.is_set():
            first_locked.set()
            assert attempted.wait(5)

    monkeypatch.setattr(store, "_write", concurrent_write)
    monkeypatch.setattr(store, "_lock_kind", held_kind_lock)

    def create():
        barrier.wait()
        try:
            return service.create("a" * 32, "deadline", deadline_at=10)
        except BetaStoreError:
            return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(create)
        second = pool.submit(create)
        winners = [wait for wait in (first.result(), second.result()) if wait is not None]
    assert len(winners) == 1
    assert service.resolve(winners[0]["id"]) is not None
    assert service.create("a" * 32, "deadline", deadline_at=20)["id"] != winners[0]["id"]


@pytest.mark.asyncio
async def test_scanner_rotates_condition_pr_budget(scan_board):  # noqa: F811
    """An unmet first batch cannot starve later PR waits."""
    from omnigent.factory.beta.waits import ConditionWaits
    from tests.factory.test_board_scan import _GitHub, _in_review, _scanner

    board, clock = scan_board
    project = board.project()
    role = board.role(project, "Engineer")
    service = ConditionWaits(board.factory.beta, project.id)
    for number in range(1, 12):
        ticket = _in_review(board, project, role, [])
        service.create(
            ticket["id"],
            "pr_merged",
            target_ref=f"https://github.com/example/project/pull/{number}",
        )
    fake = _GitHub(dict.fromkeys(range(1, 12), "open"), clock)
    board.worker = _scanner(board, clock, fake)
    await board.worker._board_scan.maybe_scan(leased=False)
    assert sum(fake.pull_reads.values()) == 10
    clock.now += 61
    await board.worker._board_scan.maybe_scan(leased=False)
    assert len(fake.pull_reads) == 11


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["reminder", "mark_due"])
async def test_scanner_retries_partial_wake(scan_board, monkeypatch, failure):  # noqa: F811
    """A transaction failure on either side of the reminder never loses or duplicates it."""
    from sqlalchemy import event

    from omnigent.factory.beta.waits import ConditionWaits
    from tests.factory.test_board_scan import _GitHub, _in_review, _reminders, _scanner

    board, clock = scan_board
    project = board.project()
    role = board.role(project, "Engineer")
    ticket = _in_review(board, project, role, [])
    service = ConditionWaits(board.factory.beta, project.id)
    wait = service.create(ticket["id"], "deadline", deadline_at=int(clock()))
    board.worker = _scanner(board, clock, _GitHub({}))
    engine = board.factory.beta._engine
    failed = False

    def fail_write(_connection, _cursor, statement, _parameters, _context, _executemany):
        nonlocal failed
        sql = statement.lower().lstrip()
        target = (
            "insert into project_ticket_events"
            if failure == "reminder"
            else "update beta_factory_docs set payload"
        )
        if not failed and sql.startswith(target):
            failed = True
            raise RuntimeError("injected transaction failure")

    event.listen(engine, "before_cursor_execute", fail_write)
    try:
        await board.worker._board_scan.maybe_scan(leased=False)
    finally:
        event.remove(engine, "before_cursor_execute", fail_write)
    assert failed
    stored = service.get(wait["id"])
    assert stored is not None and stored["status"] == "waiting"
    assert len(_reminders(board, project, ticket)) == (0 if failure == "reminder" else 1)
    clock.now += 61
    await board.worker._board_scan.maybe_scan(leased=False)
    stored = service.get(wait["id"])
    assert stored is not None and stored["status"] == "due"
    assert len(_reminders(board, project, ticket)) == 1
