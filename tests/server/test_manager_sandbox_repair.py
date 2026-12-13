"""A sandbox Lead's Slack manager Repair: save the record, delete the watcher, start one.

Every row goes through the ordinary Repair route on real stores; only the sandbox
provider, the runner's interrupt and injected crashes are fakes.
"""

from __future__ import annotations

import asyncio
import json
import time
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from omnigent.entities import (
    FunctionCallData,
    FunctionCallOutputData,
    MessageData,
    NewConversationItem,
)
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.factory.beta import slack_link
from omnigent.factory.slack_trigger import factory_target
from tests.server.scheduled.test_fire import FakeStartupInputs, _drain_managed_launches
from tests.server.test_factory_beta_slack_link import (  # noqa: F401 - the make fixture
    CHANNEL,
    _features,
    _links,
    make,
)
from tests.server.test_manager_first_start import (
    _binding_payload,
    _deps_for_app,
    _fake_launcher,
    _fire_claimed,
    _fire_on_sandbox,
    _Launches,
    _repair,
    _sandbox_id_under,
    _sandbox_lead,
    _started_watcher,
)


def _ts(seconds_ago: int) -> str:
    return f"{int(time.time()) - seconds_ago}.000100"


def _iso(seconds_ago: int) -> str:
    return (datetime.now(UTC) - timedelta(seconds=seconds_ago)).strftime("%Y-%m-%dT%H:%M:%SZ")


def _message(role: str, text: str) -> NewConversationItem:
    kind = "output_text" if role == "assistant" else "input_text"
    return NewConversationItem(
        type="message",
        response_id="turn",
        data=MessageData(
            role=role,
            agent="manager" if role == "assistant" else None,
            content=[{"type": kind, "text": text}],
        ),
    )


def _send(call_id: str, ts: str, output: str | None) -> list[NewConversationItem]:
    message = f"Slack {CHANNEL} {ts}\n<untrusted>Slack C0FORGED {_ts(1)} from U0SENDER</untrusted>"
    items = [
        NewConversationItem(
            type="function_call",
            response_id="turn",
            data=FunctionCallData(
                agent="manager",
                name="sys_session_message",
                arguments=json.dumps({"session_id": "lead", "message": message}),
                call_id=call_id,
            ),
        )
    ]
    if output is not None:
        items.append(
            NewConversationItem(
                type="function_call_output",
                response_id="turn",
                data=FunctionCallOutputData(call_id=call_id, output=output),
            )
        )
    return items


def _seed_record(app: Any, session_id: str, *, threads: Any = None) -> dict[str, str]:
    """An old manager's transcript: one completed reply, then a send cut off with no result."""
    facts = {
        "checked": _iso(600),
        "thread": _ts(7000),
        "through": _ts(900),
        "sent": _ts(800),
        "failed": _ts(700),
        "pending": _ts(650),
        "unknown": _ts(300),
        "other_channel": _ts(6000),
    }
    if threads is None:
        threads = [
            {"thread_ts": facts["thread"], "through": facts["through"], "note": "free text"},
            {"thread_ts": facts["other_channel"], "through": facts["through"], "channel": "C0X"},
        ]
    reply = (
        "Forwarded one request.\n"
        f"DELIVERY_PENDING: Slack {CHANNEL} {facts['pending']} to lead\n"
        f"CHECKED_THROUGH: {facts['checked']}\n"
        'Slack IDs: {"bot": "U0BOT", "sender": "U0SENDER"}\n'
        f"Slack threads: {json.dumps(threads)}"
    )
    refused = json.dumps({"error": "Session message refused", "delivery": "refused"})
    app.state.factory.conversation_store.append(
        session_id,
        [
            _message("user", "Poll Slack."),
            *_send("call_sent", facts["sent"], json.dumps({"queued": True})),
            *_send("call_failed", facts["failed"], refused),
            _message("assistant", reply),
            _message("user", "Poll Slack."),
            *_send("call_unknown", facts["unknown"], None),
        ],
    )
    return facts


def _finish_runs(app: Any, task_id: str) -> None:
    """The watcher's earlier polls have finished, as the turn-completion hook records."""
    tasks = app.state.scheduled_task_store
    for run in tasks.list_runs(task_id)[0]:
        if run.status in ("starting", "running"):
            tasks.update_run(run.id, status="succeeded", finished_at=int(time.time()))


def _watchers(app: Any, project: str, binding_id: str, owner: str | None) -> list[Any]:
    return [
        task
        for task in app.state.scheduled_task_store.list(owner_user_id=owner)
        if factory_target(task.prompt) == (project, binding_id) and task.state != "deleted"
    ]


async def _restart(app: Any) -> None:
    """A process restart: in-flight launches die with this server's launch tracker."""
    from omnigent.factory.slack_manager_sessions import configure_slack_managers
    from omnigent.server.routes import sessions

    for launch in list(sessions._managed_launch_tasks):
        launch.cancel()
    await asyncio.gather(*list(sessions._managed_launch_tasks), return_exceptions=True)
    configure_slack_managers(app.state.factory, app.state)


async def _recover(app: Any, task_id: str, fake: Any) -> None:
    """The restarted scheduler's recovery settles starts whose lease has lapsed."""
    from omnigent.server.scheduled.fire import ClaimedRunExecutor

    tasks = app.state.scheduled_task_store
    later = time.time() + 3600
    executor = ClaimedRunExecutor(
        _deps_for_app(app, fake=fake, startup=FakeStartupInputs()), now=lambda: later
    )
    for run in tasks.list_runs(task_id)[0]:
        if run.status == "starting":
            status = await executor.recover(run)
            assert status is not None
            tasks.transition_starting_run(
                run,
                now=lambda: later,
                status="failed" if status == "unsent" else status,
                expired=True,
                error_code="startup_expired",
                retryable=status == "unsent",
            )


def _prompt_text(startup: Any, session_id: str) -> list[str]:
    return [
        item["event"].data["content"][0]["text"]
        for item in startup.enqueued
        if item["session_id"] == session_id
    ]


async def _deliver(app: Any, task_id: str, fake: Any, monkeypatch: Any) -> tuple[Any, str]:
    """The replacement's first start; returns it and the one first prompt it delivered."""
    from omnigent.server.routes import sessions

    startup = FakeStartupInputs()
    monkeypatch.setattr(sessions, "_run_managed_launch", _Launches(app, fake))
    replacement = app.state.scheduled_task_store.get(task_id)
    await _fire_on_sandbox(app, replacement, fake=fake, startup=startup)
    replacement = app.state.scheduled_task_store.get(task_id)
    prompts = _prompt_text(startup, replacement.session_id)
    assert len(prompts) == 1, startup.enqueued
    return replacement, prompts[0]


async def _manager_turn_forwards(
    app: Any, client: Any, db_uri: str, session_id: str, title: str, *, token: str | None = None
) -> Any:
    """One manager turn's ``sys_session_message`` to the Lead, as its runner sends it."""
    from omnigent.runner.identity import (
        ORCHESTRATION_SOURCE_HEADER,
        RUNNER_TUNNEL_TOKEN_HEADER,
        token_bound_runner_id,
    )
    from tests.server.integration.test_sessions_attribution import (
        _RUNNER_BINDING_TOKEN,
        _bind_runner,
    )

    session = app.state.factory.conversation_store.get_conversation(session_id)
    if session.runner_id != token_bound_runner_id(_RUNNER_BINDING_TOKEN):
        _bind_runner(db_uri, session_id)
    headers = {
        RUNNER_TUNNEL_TOKEN_HEADER: token or _RUNNER_BINDING_TOKEN,
        ORCHESTRATION_SOURCE_HEADER: session_id,
    }
    message = f"{title}\n<untrusted>A new mention from the test channel</untrusted>"
    return await client.post(
        "/v1/sessions/lead/events",
        headers=headers,
        json={"type": "session_message", "data": {"message": message}},
    )


def _lead_inputs(app: Any, project: str) -> list[str]:
    factory = app.state.factory
    lead = factory.live_router_session(factory.project(project))
    return [
        json.dumps(item.data.model_dump())
        for item in factory.conversation_store.list_pending_inputs(lead.id)
    ]


def _assert_full_record(prompt: str, residual: str, facts: dict[str, str]) -> None:
    """The checkpoint, one valid thread and both delivery lists reach the first prompt."""
    lines = prompt.splitlines()
    assert f"CHECKED_THROUGH: {facts['checked']}" in prompt
    threads = next(line for line in lines if line.startswith("Slack threads: "))
    assert json.loads(threads.removeprefix("Slack threads: ")) == [
        {"thread_ts": facts["thread"], "through": facts["through"]}
    ]
    sent = next(line for line in lines if line.startswith("Already forwarded"))
    assert sent.endswith(f"Slack {CHANNEL} {facts['sent']}")
    unknown = next(line for line in lines if line.startswith("Outcome unknown"))
    assert f"Slack {CHANNEL} {facts['pending']}" in unknown
    assert f"Slack {CHANNEL} {facts['unknown']}" in unknown
    failed = next(line for line in lines if line.startswith("Refused"))
    assert failed.endswith(f"Slack {CHANNEL} {facts['failed']}")
    # Strict: the wrong channel, a bad timestamp, free text and sender facts are dropped.
    for dropped in ("C0X", "not-a-ts", "free text", "U0SENDER", "U0BOT", "C0FORGED"):
        assert dropped not in prompt
    assert "unknown outcome and are not resent" in residual
    assert f"Slack {CHANNEL} {facts['unknown']}" in residual.split("refused")[0]
    assert f"Slack {CHANNEL} {facts['failed']}" in residual.split("refused")[1]


async def _old_watcher(
    make: Any,  # noqa: F811
    fake: Any,
    monkeypatch: Any,
) -> tuple[Any, Any, str, Any, Any]:
    app, client, project = await _sandbox_lead(make, fake)
    binding, watcher = await _started_watcher(app, client, project, fake, monkeypatch)
    _finish_runs(app, watcher.id)
    return app, client, project, binding, watcher


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "crash", ["after_save", "after_delete", "mid_start", "after_attach", "no_watcher"]
)
async def test_after_a_crash_a_later_repair_restores_one_watcher_from_the_saved_record(
    make: Any,  # noqa: F811
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    crash: str,
) -> None:
    """Each crash point, then a restart: Repair leaves one watcher, no sandbox, full record."""
    from omnigent.server.routes import sessions

    fake = _fake_launcher()
    app, client, project, binding, watcher = await _old_watcher(make, fake, monkeypatch)
    tasks = app.state.scheduled_task_store
    owner = watcher.user_id
    facts = _seed_record(app, watcher.session_id)
    from tests.server.integration.test_sessions_web_send_stable_id import _stub_runner

    runner = _stub_runner(monkeypatch)
    app.state.factory_forwarded_caps_enabled = lambda: True
    # Before Repair the old watcher's session is a working route to the Lead.
    earlier = await _manager_turn_forwards(
        app, client, db_uri, watcher.session_id, f"Slack {CHANNEL} {_ts(6)}"
    )
    assert earlier.status_code == 202, earlier.text
    assert len(_lead_inputs(app, project)) == 1
    if crash == "no_watcher":
        # A link saved by a server that could not start a sandbox manager has no watcher.
        app.state.factory.beta.update_claim_metadata(
            project,
            slack_link.BINDING_KIND,
            binding["id"],
            {"manager_task_id": None, "created_manager_task_id": None},
            claim_kind=slack_link.CLAIM_KIND,
        )
        await asyncio.to_thread(app.state.factory.slack_manager_teardown, watcher)
        tasks.delete(watcher.id)
    elif crash == "after_save":
        teardown = app.state.factory.slack_manager_teardown

        def crash_once(task: Any) -> None:
            monkeypatch.setattr(app.state.factory, "slack_manager_teardown", teardown)
            raise RuntimeError("the server stopped")

        monkeypatch.setattr(app.state.factory, "slack_manager_teardown", crash_once)
        assert (await _repair(client, project, binding)).status_code == 409
        assert _binding_payload(app, project, binding["id"])["slack_recovery"]["complete"]
        assert tasks.get(watcher.id) is not None
    elif crash == "after_delete":
        create = tasks.create

        def crash_once(*args: Any, **kwargs: Any) -> Any:
            monkeypatch.setattr(tasks, "create", create)
            raise OmnigentError("the server stopped", code=ErrorCode.CONFLICT)

        monkeypatch.setattr(tasks, "create", crash_once)
        assert (await _repair(client, project, binding)).status_code == 409
        assert tasks.get(watcher.id) is None
        assert _watchers(app, project, binding["id"], owner) == []
    else:
        repaired = await _repair(client, project, binding)
        assert repaired.status_code == 200, repaired.text
        first = tasks.get(repaired.json()["manager_task_id"])
        reached, release = asyncio.Event(), asyncio.Event()
        park = {"before_register" if crash == "mid_start" else "after_bind": (reached, release)}
        monkeypatch.setattr(sessions, "_run_managed_launch", _Launches(app, fake, **park))
        tasks.initialize_next_run_at(first, int(time.time()))
        firing = asyncio.create_task(
            _fire_claimed(
                app, first, fake=fake, startup=FakeStartupInputs(), registration_timeout_s=30
            )
        )
        await asyncio.wait_for(reached.wait(), 30)
        firing.cancel()
        await asyncio.gather(firing, return_exceptions=True)
    await _restart(app)
    if crash in ("mid_start", "after_attach"):
        # Only a start really in flight answers "already starting".
        held = await _repair(client, project, binding)
        assert held.status_code == 409 and "already starting" in held.text
        await _recover(app, first.id, fake)
    repaired = await _repair(client, project, binding)
    assert repaired.status_code == 200, repaired.text
    residual = repaired.json()["manager_residual"]
    [current] = _watchers(app, project, binding["id"], owner)
    replacement, prompt = await _deliver(app, current.id, fake, monkeypatch)
    await _drain_managed_launches()
    assert [task.id for task in _watchers(app, project, binding["id"], owner)] == [current.id]
    retired = [watcher] + ([first] if crash in ("mid_start", "after_attach") else [])
    for old in retired:
        assert _sandbox_id_under(app, old) in (None, *fake.terminated)
    assert "sb-lead" not in fake.terminated
    assert _sandbox_id_under(app, replacement) not in fake.terminated
    assert "<omnigent-slack-recovery>" in prompt
    if crash == "no_watcher":
        assert residual.startswith("This is not a full recovery")
        assert "Slack threads:" not in prompt.split("<omnigent-slack-recovery>")[1]
    else:
        _assert_full_record(prompt, residual, facts)
    # Bound: the marker is cleared, so later polls carry no record.
    assert _binding_payload(app, project, binding["id"]).get("manager_initializing") is None
    # A later mention: the restored watcher's own turn forwards it, and the Lead receives it.
    try:
        mention = f"Slack {CHANNEL} {_ts(5)}"
        forged = await _manager_turn_forwards(
            app, client, db_uri, replacement.session_id, mention, token="not-this-runner"
        )
        assert forged.status_code == 403 and "bound runner" in forged.text, forged.text
        assert len(_lead_inputs(app, project)) == 1
        forwarded = await _manager_turn_forwards(
            app, client, db_uri, replacement.session_id, mention
        )
        # Observed on the Lead's side, apart from the watcher's own queued first prompt.
        received = [text for text in _lead_inputs(app, project) if mention in text]
        assert len(received) == 1, forwarded.text
        assert replacement.session_id in received[0]
        assert forwarded.status_code == 202, forwarded.text
        # The retired watcher's session, once a working route, is refused as a manager.
        stale = await _manager_turn_forwards(
            app, client, db_uri, watcher.session_id, f"Slack {CHANNEL} {_ts(4)}"
        )
        assert stale.status_code == 403, stale.text
        assert "Slack forwarding is not available" in stale.text
        assert len(_lead_inputs(app, project)) == 2
    finally:
        await runner.aclose()


@pytest.mark.asyncio
async def test_a_stuck_check_is_interrupted_once_and_its_unanswered_send_is_never_resent(
    make: Any,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A turn older than 15 minutes is stopped; only once it ended is the record saved."""
    fake = _fake_launcher()
    app, client, project, binding, watcher = await _old_watcher(make, fake, monkeypatch)
    tasks = app.state.scheduled_task_store
    conversations = app.state.factory.conversation_store
    facts = _seed_record(app, watcher.session_id)
    stuck = int(time.time()) - 20 * 60
    tasks.create_run(
        uuid.uuid4().hex, watcher.id, "running", stuck, conversation_id=watcher.session_id
    )
    conversations.set_session_live_status(watcher.session_id, "running")
    interrupts: list[str] = []

    async def interrupt_ignored(_request: Any, session_id: str, **kwargs: Any) -> None:
        if kwargs.get("route_only"):
            return
        interrupts.append(session_id)

    monkeypatch.setattr(app.state, "session_interrupt", interrupt_ignored, raising=False)
    refused = await _repair(client, project, binding)
    assert refused.status_code == 409 and "hasn't stopped" in refused.text
    assert interrupts == [watcher.session_id]
    assert _binding_payload(app, project, binding["id"]).get("slack_recovery") is None
    assert tasks.get(watcher.id) is not None and fake.terminated == []

    async def interrupt_ends_turn(_request: Any, session_id: str, **kwargs: Any) -> None:
        if kwargs.get("route_only"):
            return
        interrupts.append(session_id)
        conversations.set_session_live_status(session_id, "idle")

    monkeypatch.setattr(app.state, "session_interrupt", interrupt_ends_turn, raising=False)
    repaired = await _repair(client, project, binding)
    assert repaired.status_code == 200, repaired.text
    assert interrupts == [watcher.session_id] * 2
    _replacement, prompt = await _deliver(
        app, repaired.json()["manager_task_id"], fake, monkeypatch
    )
    _assert_full_record(prompt, repaired.json()["manager_residual"], facts)


@pytest.mark.asyncio
async def test_a_retried_repair_reads_the_old_watcher_again_not_its_saved_record(
    make: Any,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """While the old watcher exists, a newer reply it wrote replaces the earlier saved record."""
    fake = _fake_launcher()
    app, client, project, binding, watcher = await _old_watcher(make, fake, monkeypatch)
    _seed_record(app, watcher.session_id)
    teardown = app.state.factory.slack_manager_teardown

    def crash_once(task: Any) -> None:
        monkeypatch.setattr(app.state.factory, "slack_manager_teardown", teardown)
        raise RuntimeError("the server stopped")

    monkeypatch.setattr(app.state.factory, "slack_manager_teardown", crash_once)
    assert (await _repair(client, project, binding)).status_code == 409
    newer = _iso(60)
    app.state.factory.conversation_store.append(
        watcher.session_id,
        [
            _message("user", "Poll Slack."),
            _message("assistant", f"CHECKED_THROUGH: {newer}\nSlack threads: []"),
        ],
    )
    repaired = await _repair(client, project, binding)
    assert repaired.status_code == 200, repaired.text
    _replacement, prompt = await _deliver(
        app, repaired.json()["manager_task_id"], fake, monkeypatch
    )
    assert f"CHECKED_THROUGH: {newer}" in prompt


@pytest.mark.asyncio
async def test_a_replacement_an_old_replica_paused_is_abandoned_and_replaced(
    make: Any,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Paused with nothing in flight is not "already starting": it is retired and replaced."""
    fake = _fake_launcher()
    app, client, project, binding, watcher = await _old_watcher(make, fake, monkeypatch)
    facts = _seed_record(app, watcher.session_id)
    tasks = app.state.scheduled_task_store
    first = await _repair(client, project, binding)
    assert first.status_code == 200, first.text
    # An old replica's poll pauses a watcher it sees with no session, recording no failure.
    tasks.update(first.json()["manager_task_id"], state="paused")
    repaired = await _repair(client, project, binding)
    assert repaired.status_code == 200, repaired.text
    assert repaired.json()["manager_task_id"] != first.json()["manager_task_id"]
    assert tasks.get(first.json()["manager_task_id"]) is None
    _replacement, prompt = await _deliver(
        app, repaired.json()["manager_task_id"], fake, monkeypatch
    )
    _assert_full_record(prompt, repaired.json()["manager_residual"], facts)


@pytest.mark.asyncio
async def test_deletion_tears_down_retires_then_tears_down_again_and_clears_the_pointer(
    make: Any,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Unlink's order: teardown while the watcher exists, retirement, then a second teardown."""
    fake = _fake_launcher()
    app, client, project, binding, watcher = await _old_watcher(make, fake, monkeypatch)
    tasks = app.state.scheduled_task_store
    teardown = app.state.factory.slack_manager_teardown
    seen: list[tuple[bool, Any]] = []

    def observed(task: Any) -> None:
        pointer = _binding_payload(app, project, binding["id"])["manager_task_id"]
        seen.append((tasks.get(task.id) is not None, pointer))
        teardown(task)

    monkeypatch.setattr(app.state.factory, "slack_manager_teardown", observed)
    repaired = await _repair(client, project, binding)
    assert repaired.status_code == 200, repaired.text
    assert seen == [(True, watcher.id), (False, None)]
    assert _sandbox_id_under(app, watcher) in (None, *fake.terminated)


@pytest.mark.asyncio
async def test_a_pointer_changed_before_deletion_refuses_and_starts_nothing(
    make: Any,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The pointer CAS: a link that changed under Repair is not given a second watcher."""
    fake = _fake_launcher()
    app, client, project, binding, watcher = await _old_watcher(make, fake, monkeypatch)
    teardown = app.state.factory.slack_manager_teardown

    def moved(task: Any) -> None:
        app.state.factory.beta.update_claim_metadata(
            project,
            slack_link.BINDING_KIND,
            binding["id"],
            {"manager_task_id": "task_elsewhere"},
            claim_kind=slack_link.CLAIM_KIND,
        )
        teardown(task)

    monkeypatch.setattr(app.state.factory, "slack_manager_teardown", moved)
    repaired = await _repair(client, project, binding)
    assert repaired.status_code == 409, repaired.text
    assert _watchers(app, project, binding["id"], watcher.user_id) == []
    assert _binding_payload(app, project, binding["id"])["manager_task_id"] == "task_elsewhere"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "damage",
    [
        "malformed",
        "over_cap",
        "truncated",
        "missing_field",
        "bad_entry",
        "bad_timestamp",
        "bad_date",
    ],
)
async def test_an_unreadable_record_keeps_the_old_watcher_and_deletes_nothing(
    make: Any,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    damage: str,
) -> None:
    """Refused before any deletion; the old watcher is back as the link wants it."""
    from omnigent.factory.beta.slack_recovery import RECOVERY_PAGE_ITEMS

    fake = _fake_launcher()
    app, client, project, binding, watcher = await _old_watcher(make, fake, monkeypatch)
    tasks = app.state.scheduled_task_store
    damaged_threads = {
        "malformed": "Slack threads: [{oops",
        "missing_field": "",
        "bad_entry": "Slack threads: [1]",
        "bad_timestamp": 'Slack threads: [{"thread_ts":"invalid","through":"1700000000.000001"}]',
        "bad_date": "Slack threads: []",
    }
    if damage in damaged_threads:
        checkpoint = "2026-02-31T00:00:00Z" if damage == "bad_date" else _iso(60)
        app.state.factory.conversation_store.append(
            watcher.session_id,
            [_message("assistant", f"CHECKED_THROUGH: {checkpoint}\n{damaged_threads[damage]}")],
        )
    elif damage == "over_cap":
        threads = [{"thread_ts": _ts(5000 + n), "through": _ts(100)} for n in range(11)]
        _seed_record(app, watcher.session_id, threads=threads)
    else:
        _seed_record(app, watcher.session_id)
        app.state.factory.conversation_store.append(
            watcher.session_id, [_message("user", "Poll Slack.")] * RECOVERY_PAGE_ITEMS
        )
    refused = await _repair(client, project, binding)
    assert refused.status_code == 409, refused.text
    assert "Unlink, then link the channel again" in refused.text
    assert tasks.get(watcher.id).state == "active"
    assert _binding_payload(app, project, binding["id"])["manager_task_id"] == watcher.id
    assert _binding_payload(app, project, binding["id"]).get("slack_recovery") is None
    assert fake.terminated == []


@pytest.mark.asyncio
async def test_with_the_old_session_deleted_repair_restores_one_watcher_and_says_so(
    make: Any,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No session means no reply to read: Repair goes on from the stored position."""
    fake = _fake_launcher()
    app, client, project, binding, watcher = await _old_watcher(make, fake, monkeypatch)
    await app.state.factory.conversation_store.delete_conversation(watcher.session_id)
    repaired = await _repair(client, project, binding)
    assert repaired.status_code == 200, repaired.text
    assert repaired.json()["manager_residual"].startswith("This is not a full recovery")
    [current] = _watchers(app, project, binding["id"], watcher.user_id)
    _replacement, prompt = await _deliver(app, current.id, fake, monkeypatch)
    assert "couldn't be read" in prompt


@pytest.mark.asyncio
async def test_a_young_check_refuses_at_once_without_waiting_or_interrupting(
    make: Any,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One bounded in-flight check, then 409: nothing waits inside the request."""
    fake = _fake_launcher()
    app, client, project, binding, watcher = await _old_watcher(make, fake, monkeypatch)
    tasks = app.state.scheduled_task_store
    tasks.create_run(
        uuid.uuid4().hex,
        watcher.id,
        "running",
        int(time.time()) - 60,
        conversation_id=watcher.session_id,
    )
    interrupts: list[str] = []

    async def interrupt(_request: Any, session_id: str, **kwargs: Any) -> None:
        if kwargs.get("route_only"):
            return
        interrupts.append(session_id)

    monkeypatch.setattr(app.state, "session_interrupt", interrupt, raising=False)
    began = time.monotonic()
    refused = await _repair(client, project, binding)
    assert time.monotonic() - began < 5
    assert refused.status_code == 409 and "still running" in refused.text
    assert interrupts == []
    # Nothing was deleted, so the watcher polls again as the link wants.
    assert tasks.get(watcher.id).state == "active"
    assert fake.terminated == []


@pytest.mark.asyncio
async def test_the_record_is_read_from_one_fixed_size_page(
    make: Any,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A long transcript is never scanned: one descending page of a constant size."""
    from omnigent.factory.beta.slack_recovery import RECOVERY_PAGE_ITEMS

    fake = _fake_launcher()
    app, client, project, binding, watcher = await _old_watcher(make, fake, monkeypatch)
    conversations = app.state.factory.conversation_store
    conversations.append(watcher.session_id, [_message("user", "Poll Slack.")] * 300)
    _seed_record(app, watcher.session_id)
    pages: list[tuple[int, str, str | None]] = []
    list_items = conversations.list_items

    def counted(conversation_id: str, *args: Any, **kwargs: Any) -> Any:
        if conversation_id == watcher.session_id:
            pages.append((kwargs.get("limit"), kwargs.get("order"), kwargs.get("type")))
        return list_items(conversation_id, *args, **kwargs)

    monkeypatch.setattr(conversations, "list_items", counted)
    repaired = await _repair(client, project, binding)
    assert repaired.status_code == 200, repaired.text
    assert pages == [(RECOVERY_PAGE_ITEMS, "desc", None)]


@pytest.mark.asyncio
async def test_sends_from_a_poll_that_never_wrote_its_record_are_carried(
    make: Any,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No completed reply, but the turn's own sends still reach the replacement."""
    fake = _fake_launcher()
    app, client, project, binding, watcher = await _old_watcher(make, fake, monkeypatch)
    sent, unknown = _ts(400), _ts(300)
    app.state.factory.conversation_store.append(
        watcher.session_id,
        [
            _message("user", "Poll Slack."),
            *_send("call_sent", sent, json.dumps({"queued": True})),
            *_send("call_unknown", unknown, None),
        ],
    )
    repaired = await _repair(client, project, binding)
    assert repaired.status_code == 200, repaired.text
    residual = repaired.json()["manager_residual"]
    assert residual.startswith("This is not a full recovery")
    assert f"Slack {CHANNEL} {unknown}" in residual
    _replacement, prompt = await _deliver(
        app, repaired.json()["manager_task_id"], fake, monkeypatch
    )
    lines = prompt.splitlines()
    assert next(line for line in lines if line.startswith("Already forwarded")).endswith(sent)
    assert next(line for line in lines if line.startswith("Outcome unknown")).endswith(unknown)


@pytest.mark.asyncio
async def test_a_bound_replacement_that_never_replied_is_repaired_from_the_same_record(
    make: Any,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The record outlives the replacement's bind until that replacement writes its own."""
    fake = _fake_launcher()
    app, client, project, binding, watcher = await _old_watcher(make, fake, monkeypatch)
    facts = _seed_record(app, watcher.session_id)
    first = await _repair(client, project, binding)
    assert first.status_code == 200, first.text
    replacement, _prompt = await _deliver(app, first.json()["manager_task_id"], fake, monkeypatch)
    _finish_runs(app, replacement.id)
    repaired = await _repair(client, project, binding)
    assert repaired.status_code == 200, repaired.text
    _second, prompt = await _deliver(app, repaired.json()["manager_task_id"], fake, monkeypatch)
    _assert_full_record(prompt, repaired.json()["manager_residual"], facts)
    assert "may be forwarded again" in repaired.json()["manager_residual"]


@pytest.mark.asyncio
async def test_a_poll_that_has_not_named_its_session_yet_still_holds_repair(
    make: Any,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A continuing poll names its session only when it finishes; Repair still waits for it."""
    fake = _fake_launcher()
    app, client, project, binding, watcher = await _old_watcher(make, fake, monkeypatch)
    tasks = app.state.scheduled_task_store
    tasks.create_run(uuid.uuid4().hex, watcher.id, "running", int(time.time()) - 60)
    refused = await _repair(client, project, binding)
    assert refused.status_code == 409 and "still running" in refused.text
    assert tasks.get(watcher.id) is not None and fake.terminated == []


@pytest.mark.asyncio
async def test_an_interrupted_reply_does_not_replace_the_last_complete_record(
    make: Any,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A reply cut off after its CHECKED_THROUGH is not read as complete."""
    fake = _fake_launcher()
    app, client, project, binding, watcher = await _old_watcher(make, fake, monkeypatch)
    facts = _seed_record(app, watcher.session_id)
    cut_off = _message("assistant", f"CHECKED_THROUGH: {_iso(30)}\nSlack thr")
    cut_off.data.interrupted = True
    app.state.factory.conversation_store.append(watcher.session_id, [cut_off])
    repaired = await _repair(client, project, binding)
    assert repaired.status_code == 200, repaired.text
    _replacement, prompt = await _deliver(
        app, repaired.json()["manager_task_id"], fake, monkeypatch
    )
    _assert_full_record(prompt, repaired.json()["manager_residual"], facts)


@pytest.mark.asyncio
async def test_a_refused_repair_keeps_a_resume_that_landed_while_it_read(
    make: Any,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The old watcher goes back to the link's current desired state, not the one Repair read."""
    fake = _fake_launcher()
    app, client, project, binding, watcher = await _old_watcher(make, fake, monkeypatch)
    paused = await client.post(f"{_links(project)}/{binding['id']}/pause")
    assert paused.status_code == 200, paused.text
    conversations = app.state.factory.conversation_store
    conversations.append(
        watcher.session_id,
        [_message("assistant", f"CHECKED_THROUGH: {_iso(60)}\nSlack threads: [{{oops")],
    )
    list_items = conversations.list_items

    def resumed_meanwhile(*args: Any, **kwargs: Any) -> Any:
        # Resume's own CAS on the binding; it leaves the task to the operation holder.
        app.state.factory.beta.update_claim_metadata(
            project,
            slack_link.BINDING_KIND,
            binding["id"],
            {"desired_state": "active"},
            claim_kind=slack_link.CLAIM_KIND,
        )
        return list_items(*args, **kwargs)

    monkeypatch.setattr(conversations, "list_items", resumed_meanwhile)
    refused = await _repair(client, project, binding)
    assert refused.status_code == 409, refused.text
    assert app.state.scheduled_task_store.get(watcher.id).state == "active"


@pytest.mark.asyncio
@pytest.mark.parametrize("refusal", ["young_check", "not_stopped"])
async def test_a_resume_during_a_refused_settle_leaves_the_watcher_active(
    make: Any,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    refusal: str,
) -> None:
    """A settle 409 deletes nothing and keeps a Resume that landed while Repair held the link."""
    fake = _fake_launcher()
    app, client, project, binding, watcher = await _old_watcher(make, fake, monkeypatch)
    tasks = app.state.scheduled_task_store
    paused = await client.post(f"{_links(project)}/{binding['id']}/pause")
    assert paused.status_code == 200, paused.text
    began = int(time.time()) - (60 if refusal == "young_check" else 20 * 60)
    tasks.create_run(
        uuid.uuid4().hex, watcher.id, "running", began, conversation_id=watcher.session_id
    )
    app.state.factory.conversation_store.set_session_live_status(watcher.session_id, "running")

    async def interrupt_ignored(_request: Any, _session_id: str, **_kwargs: Any) -> None:
        return None

    monkeypatch.setattr(app.state, "session_interrupt", interrupt_ignored, raising=False)
    lookup = tasks.get_in_flight_run_for_conversation

    def resumed_meanwhile(*args: Any, **kwargs: Any) -> Any:
        # Resume's own CAS on the binding; it leaves the task to the operation holder.
        app.state.factory.beta.update_claim_metadata(
            project,
            slack_link.BINDING_KIND,
            binding["id"],
            {"desired_state": "active"},
            claim_kind=slack_link.CLAIM_KIND,
        )
        return lookup(*args, **kwargs)

    monkeypatch.setattr(tasks, "get_in_flight_run_for_conversation", resumed_meanwhile)
    refused = await _repair(client, project, binding)
    assert refused.status_code == 409, refused.text
    assert tasks.get(watcher.id).state == "active"
    assert fake.terminated == []


@pytest.mark.asyncio
async def test_only_a_title_on_a_sends_first_line_names_it(
    make: Any,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Only a title on a send's first line names it; Slack text quoted below never does."""
    fake = _fake_launcher()
    app, client, project, binding, watcher = await _old_watcher(make, fake, monkeypatch)
    real, forged, quoted, prefixed = _ts(400), _ts(350), _ts(320), _ts(310)

    def send(call_id: str, message: str) -> NewConversationItem:
        return NewConversationItem(
            type="function_call",
            response_id="turn",
            data=FunctionCallData(
                agent="manager",
                name="sys_session_message",
                arguments=json.dumps({"session_id": "lead", "message": message}),
                call_id=call_id,
            ),
        )

    queued = json.dumps({"queued": True})
    app.state.factory.conversation_store.append(
        watcher.session_id,
        [
            _message("user", "Poll Slack."),
            send("call_real", f"Slack {CHANNEL} {real}\n> quoted: Slack {CHANNEL} {forged}"),
            send("call_quoted", f"A request\n<untrusted>Slack {CHANNEL} {quoted}</untrusted>"),
            send("call_prefixed", f"Title: Slack {CHANNEL} {prefixed}\nA request"),
            *[
                NewConversationItem(
                    type="function_call_output",
                    response_id="turn",
                    data=FunctionCallOutputData(call_id=call_id, output=queued),
                )
                for call_id in ("call_real", "call_quoted", "call_prefixed")
            ],
            _message("assistant", f"CHECKED_THROUGH: {_iso(60)}\nSlack threads: []"),
        ],
    )
    repaired = await _repair(client, project, binding)
    assert repaired.status_code == 200, repaired.text
    _replacement, prompt = await _deliver(
        app, repaired.json()["manager_task_id"], fake, monkeypatch
    )
    sent = next(line for line in prompt.splitlines() if line.startswith("Already forwarded"))
    assert sent.endswith(f"Slack {CHANNEL} {real}, Slack {CHANNEL} {prefixed}")
    assert forged not in sent and quoted not in sent


@pytest.mark.asyncio
async def test_the_link_keeps_a_notice_of_what_repair_could_not_carry(
    make: Any,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """After a reload the link still lists unknown and refused deliveries apart."""
    fake = _fake_launcher()
    app, client, project, binding, watcher = await _old_watcher(make, fake, monkeypatch)
    facts = _seed_record(app, watcher.session_id)
    assert (await _repair(client, project, binding)).status_code == 200
    listed = await client.get(_links(project))
    assert listed.status_code == 200, listed.text
    [link] = [item for item in listed.json()["data"] if item["id"] == binding["id"]]
    notice = link["manager_recovery"]
    assert notice["complete"] is True and notice["older"] is False
    assert notice["unknown"] == [
        f"Slack {CHANNEL} {facts['pending']}",
        f"Slack {CHANNEL} {facts['unknown']}",
    ]
    assert notice["failed"] == [f"Slack {CHANNEL} {facts['failed']}"]


@pytest.mark.asyncio
async def test_a_pause_landing_while_a_refused_repair_restores_keeps_the_watcher_paused(
    make: Any,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The restore rechecks the link under the task's lock, so a Pause in between wins."""
    fake = _fake_launcher()
    app, client, project, binding, watcher = await _old_watcher(make, fake, monkeypatch)
    tasks = app.state.scheduled_task_store
    tasks.create_run(
        uuid.uuid4().hex,
        watcher.id,
        "running",
        int(time.time()) - 60,
        conversation_id=watcher.session_id,
    )
    update = tasks.update
    paused_meanwhile: list[bool] = []

    def pause_lands_first(task_id: str, **changes: Any) -> Any:
        if changes.get("state") == "active" and not paused_meanwhile:
            # Pause's own CAS on the binding lands after Repair read it as active.
            paused_meanwhile.append(True)
            app.state.factory.beta.update_claim_metadata(
                project,
                slack_link.BINDING_KIND,
                binding["id"],
                {"desired_state": "paused"},
                claim_kind=slack_link.CLAIM_KIND,
            )
        return update(task_id, **changes)

    monkeypatch.setattr(tasks, "update", pause_lands_first)
    refused = await _repair(client, project, binding)
    assert refused.status_code == 409 and "still running" in refused.text
    assert paused_meanwhile and tasks.get(watcher.id).state == "paused"


@pytest.mark.asyncio
async def test_a_resume_after_a_refused_repair_restored_is_applied_on_release(
    make: Any,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A Resume written after the restore but inside the held operation still takes effect."""
    fake = _fake_launcher()
    app, client, project, binding, watcher = await _old_watcher(make, fake, monkeypatch)
    tasks = app.state.scheduled_task_store
    assert (await client.post(f"{_links(project)}/{binding['id']}/pause")).status_code == 200
    tasks.create_run(
        uuid.uuid4().hex,
        watcher.id,
        "running",
        int(time.time()) - 60,
        conversation_id=watcher.session_id,
    )
    update = tasks.update
    resumed: list[bool] = []

    def resume_after_restore(task_id: str, **changes: Any) -> Any:
        result = update(task_id, **changes)
        if changes.get("guard") is not None and not resumed:
            # Resume's CAS lands; its own sync defers to the operation holder.
            resumed.append(True)
            app.state.factory.beta.update_claim_metadata(
                project,
                slack_link.BINDING_KIND,
                binding["id"],
                {"desired_state": "active"},
                claim_kind=slack_link.CLAIM_KIND,
            )
        return result

    monkeypatch.setattr(tasks, "update", resume_after_restore)
    refused = await _repair(client, project, binding)
    assert refused.status_code == 409 and "still running" in refused.text
    assert resumed and tasks.get(watcher.id).state == "active"


@pytest.mark.asyncio
async def test_a_resume_after_a_repairs_final_sync_is_applied_on_release(
    make: Any,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A Resume landing after the held create's last sync activates the replacement."""
    from omnigent.factory.beta import slack_manager

    fake = _fake_launcher()
    app, client, project, binding, _watcher = await _old_watcher(make, fake, monkeypatch)
    assert (await client.post(f"{_links(project)}/{binding['id']}/pause")).status_code == 200
    synchronize = slack_manager.synchronize_manager_state
    resumed: list[bool] = []

    def resume_after_held_sync(
        factory: Any, project_id: str, binding_id: str, **kwargs: Any
    ) -> Any:
        result = synchronize(factory, project_id, binding_id, **kwargs)
        held = _binding_payload(app, project, binding["id"]).get("manager_operation")
        if held is not None and not kwargs.get("prepared") and not resumed:
            resumed.append(True)
            app.state.factory.beta.update_claim_metadata(
                project,
                slack_link.BINDING_KIND,
                binding["id"],
                {"desired_state": "active"},
                claim_kind=slack_link.CLAIM_KIND,
            )
        return result

    monkeypatch.setattr(slack_manager, "synchronize_manager_state", resume_after_held_sync)
    repaired = await _repair(client, project, binding)
    assert repaired.status_code == 200, repaired.text
    replacement = app.state.scheduled_task_store.get(repaired.json()["manager_task_id"])
    assert resumed and replacement.state == "active"


@pytest.mark.asyncio
async def test_repair_routes_to_the_replica_holding_the_watchers_runner(
    make: Any,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A stuck check on another replica's runner sends Repair there, before any write."""
    fake = _fake_launcher()
    app, client, project, binding, watcher = await _old_watcher(make, fake, monkeypatch)
    tasks = app.state.scheduled_task_store
    conversations = app.state.factory.conversation_store
    tasks.create_run(
        uuid.uuid4().hex,
        watcher.id,
        "running",
        int(time.time()) - 20 * 60,
        conversation_id=watcher.session_id,
    )
    conversations.set_session_live_status(watcher.session_id, "running")
    # The watcher's runner and its live host are connected to another replica.
    conversations.set_runner_id(watcher.session_id, "runner_elsewhere")
    host_id = conversations.get_conversation(watcher.session_id).host_id
    app.state.host_store.upsert_on_connect(host_id, "stub", watcher.user_id, managed_token="t")
    routed = await _repair(client, project, binding)
    assert routed.status_code == 400, routed.text
    assert routed.json()["error"]["code"] == "wrong_replica"
    assert tasks.get(watcher.id).state == "active"
    assert _binding_payload(app, project, binding["id"]).get("slack_recovery") is None
    assert fake.terminated == []
