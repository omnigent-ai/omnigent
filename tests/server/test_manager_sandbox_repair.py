"""A sandbox Lead's Slack manager Repair: save the record, delete the watcher, start one.

Every row goes through the ordinary Repair route on real stores; only the sandbox
provider, the runner and injected crashes are fakes.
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
from omnigent.factory.managed_tasks import WatcherTarget, watcher_target
from omnigent.server.startup_inputs import StartupInputContext, session_inputs
from tests.server.scheduled.test_fire import FakeStartupInputs, _drain_managed_launches
from tests.server.test_factory_beta_slack_link import (  # noqa: F401 - the make fixture
    CHANNEL,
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
    _shown,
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


# A Slack title quoted below a send's first line, which never names that send.
QUOTED_TS = "1700000000.000100"


def _send(call_id: str, ts: str, output: str | None) -> list[NewConversationItem]:
    quoted = f"<untrusted>Slack {CHANNEL} {QUOTED_TS} from U0SENDER</untrusted>"
    message = f"Slack {CHANNEL} {ts}\n{quoted}"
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
    """An old manager's transcript: one completed reply, then a send and a reply both cut off."""
    facts = {
        "checked": _iso(600),
        "thread": _ts(7000),
        "through": _ts(900),
        "sent": _ts(800),
        "failed": _ts(700),
        "rejected": _ts(750),
        "unknown_then_refused": _ts(720),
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
    rejected = {"queued": True, "item_id": "item_1", "rejected": True, "reason": "failed"}
    # A reply cut off after a newer CHECKED_THROUGH is not a completed record.
    interrupted = _message("assistant", f"CHECKED_THROUGH: {_iso(30)}\nSlack thr")
    interrupted.data.interrupted = True
    # Relay-flushed progress has no phase; a tool call after it shows it isn't a reply.
    progress = _message("assistant", "Checking the channel.")
    app.state.factory.conversation_store.append(
        session_id,
        [
            _message("user", "Poll Slack."),
            *_send("call_refused_then_sent", facts["sent"], refused),
            *_send("call_sent", facts["sent"], json.dumps({"queued": True})),
            *_send("call_failed", facts["failed"], refused),
            *_send("call_rejected", facts["rejected"], json.dumps(rejected)),
            # A later refusal never undoes a send or an uncertain outcome.
            *_send("call_sent_then_refused", facts["sent"], refused),
            *_send("call_maybe", facts["unknown_then_refused"], None),
            *_send("call_maybe_then_refused", facts["unknown_then_refused"], refused),
            _message("assistant", reply),
            _message("user", "Poll Slack."),
            progress,
            *_send("call_unknown", facts["unknown"], None),
            interrupted,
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
        if watcher_target(task.prompt) == WatcherTarget(project, binding_id, "slack_binding")
        and task.state != "deleted"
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
    deps = _deps_for_app(app, fake=fake, startup=FakeStartupInputs())
    drain = getattr(deps.sandbox_config, "shutdown_drain_s", 0.0) or 0.0
    for run in tasks.list_runs(task_id)[0]:
        if run.status == "starting":
            # Just past this run's lease and drain, whatever the wall clock's minute.
            later = max(time.time(), (run.lease_expires_at or 0) + drain) + 1
            executor = ClaimedRunExecutor(deps, now=lambda at=later: at)
            status = await executor.recover(run)
            assert status is not None
            tasks.transition_starting_run(
                run,
                now=lambda at=later: at,
                status="failed" if status == "unsent" else status,
                expired=True,
                error_code="startup_expired",
                retryable=status == "unsent",
            )


async def _deliver(app: Any, task_id: str, fake: Any, monkeypatch: Any) -> tuple[Any, str]:
    """The replacement's first start and prompt acceptance; returns it and the prompt."""
    from omnigent.server.routes import sessions

    startup = session_inputs(app)
    assert startup is not None
    monkeypatch.setattr(sessions, "_run_managed_launch", _Launches(app, fake))
    replacement = app.state.scheduled_task_store.get(task_id)
    await _fire_on_sandbox(app, replacement, fake=fake, startup=startup)
    replacement = app.state.scheduled_task_store.get(task_id)
    conversations = app.state.factory.conversation_store
    [saved] = conversations.list_pending_inputs(replacement.session_id)
    target = watcher_target(replacement.prompt)
    assert target is not None
    project, binding_id = target.project_id, target.connection_id
    assert _binding_payload(app, project, binding_id)["manager_initializing"] == task_id

    async def accept(
        context: StartupInputContext, session_id: str, _event: Any
    ) -> dict[str, bool]:
        assert await context.claim(conversations, session_id)
        return {"queued": True}

    with monkeypatch.context() as delivery_patch:
        delivery_patch.setattr(startup, "dispatch", accept)
        await startup._deliver(app, replacement.session_id, saved)
    assert conversations.list_pending_inputs(replacement.session_id) == []
    assert isinstance(saved.data, MessageData)
    return replacement, saved.data.content[0]["text"]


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


def _assert_full_record(
    prompt: str, residual: str, facts: dict[str, str], *, resent: bool = False
) -> None:
    """The checkpoint, one valid thread and both delivery lists reach the first prompt."""
    lines = prompt.splitlines()
    assert f"CHECKED_THROUGH: {facts['checked']}" in prompt
    threads = next(line for line in lines if line.startswith("Slack threads: "))
    assert json.loads(threads.removeprefix("Slack threads: ")) == [
        {"thread_ts": facts["thread"], "through": facts["through"]}
    ]
    sent = next(line for line in lines if line.startswith("Already forwarded"))
    assert f"Slack {CHANNEL} {facts['sent']}" in sent
    unknown = next(line for line in lines if line.startswith("Outcome unknown"))
    assert f"Slack {CHANNEL} {facts['pending']}" in unknown
    assert f"Slack {CHANNEL} {facts['unknown']}" in unknown
    assert f"Slack {CHANNEL} {facts['unknown_then_refused']}" in unknown
    if resent:
        # The replacement's later sends replace the earlier record's refusals.
        failed = next(line for line in lines if line.startswith("Refused"))
        assert facts["failed"] not in failed and facts["rejected"] not in failed
        # The replacement's later refusals don't undo the record's send or uncertain outcome.
        assert facts["sent"] not in failed and facts["unknown"] not in failed
        assert f"Slack {CHANNEL} {facts['failed']}" in sent
        assert f"Slack {CHANNEL} {facts['rejected']}" in unknown
    else:
        # A queued-but-rejected send is a refusal; a title refused and then sent is forwarded.
        failed = next(line for line in lines if line.startswith("Refused"))
        assert f"Slack {CHANNEL} {facts['failed']}" in failed
        assert f"Slack {CHANNEL} {facts['rejected']}" in failed
        assert facts["sent"] not in failed
        assert facts["unknown_then_refused"] not in failed
    # Strict: the wrong channel, a bad timestamp, free text, sender facts and quotes are dropped.
    for dropped in ("C0X", "free text", "U0SENDER", "U0BOT", QUOTED_TS):
        assert dropped not in prompt
    assert "unknown outcome and are not resent" in residual
    if not resent:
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


def _crash_once(monkeypatch: Any, owner: Any, name: str, error: Exception) -> None:
    """*owner.name* raises *error* once, as a server stopping there would, then works again."""
    original = getattr(owner, name)

    def crash(*_args: Any, **_kwargs: Any) -> Any:
        monkeypatch.setattr(owner, name, original)
        raise error

    monkeypatch.setattr(owner, name, crash)


# Guards Repair's resumability at every crash point, through the Lead-side delivery and refusal
# of the retired route; a reviewer would miss it because each step is correct alone and only a
# restart between them shows a lost record, a second watcher or a stale route that still works.
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "crash",
    [
        "after_save",
        "after_delete",
        "mid_start",
        "after_attach",
        "no_watcher",
        "paused_by_old_replica",
        "bound_never_replied",
        "replacement_gone",
        "hour_old_check",
    ],
)
async def test_after_a_crash_a_later_repair_restores_one_watcher_from_the_saved_record(
    make: Any,  # noqa: F811
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    crash: str,
) -> None:
    """Each crash point, then a restart: Repair leaves one watcher, no sandbox, full record."""
    from omnigent.server.routes import sessions
    from tests.server.integration.test_sessions_web_send_stable_id import _stub_runner

    fake = _fake_launcher()
    app, client, project, binding, watcher = await _old_watcher(make, fake, monkeypatch)
    tasks = app.state.scheduled_task_store
    owner = watcher.user_id
    facts = _seed_record(app, watcher.session_id)
    runner = _stub_runner(monkeypatch)
    app.state.factory_forwarded_caps_enabled = lambda: True
    # Before Repair the old watcher's session is a working route to the Lead.
    earlier = await _manager_turn_forwards(
        app, client, db_uri, watcher.session_id, f"Slack {CHANNEL} {_ts(6)}"
    )
    assert earlier.status_code == 202, earlier.text
    assert len(_lead_inputs(app, project)) == 1
    first = None
    if crash == "hour_old_check":
        from omnigent.server.scheduled.schedule import manual_trigger_key, occurrence_host_id
        from omnigent.stores.scheduled_task_store.sqlalchemy_store import _RUNNING_RUN_READ_LIMIT

        # A full page of hour-old runs remains inside the lookup's freshness window.
        in_flight_runs = [
            tasks.create_run(
                uuid.uuid4().hex,
                watcher.id,
                "running",
                int(time.time()) - 3600,
                fired_at=int(time.time()) - 3600,
                conversation_id=watcher.session_id,
            )
            for _ in range(_RUNNING_RUN_READ_LIMIT)
        ]
        conversations = app.state.factory.conversation_store
        conversations.set_session_live_status(watcher.session_id, "running")
        settled_runs: list[Any] = []

        async def interrupt_old_check(
            _request: Any, session_id: str, *, route_only: bool = False
        ) -> None:
            if route_only:
                return
            assert session_id == watcher.session_id
            settled_runs.extend(tasks.get_run(run.id) for run in in_flight_runs)
            conversations.set_session_live_status(session_id, "idle")

        monkeypatch.setattr(app.state, "session_interrupt", interrupt_old_check, raising=False)
        now = int(time.time())
        trigger_key = manual_trigger_key()
        requested = tasks.request_manual_run(
            watcher,
            now=now,
            trigger_key=trigger_key,
            host_id=occurrence_host_id(watcher, trigger_key),
        )
        assert requested is not None
        claimed = tasks.claim_pending_run(requested, now=now, lease_seconds=120)
        assert claimed is not None
        _, continued_start = claimed
        assert continued_start.conversation_id is None
        assert _binding_payload(app, project, binding["id"])["manager_initializing"] == watcher.id
        refused = await _repair(client, project, binding)
        assert refused.status_code == 409 and "still running" in refused.text, refused.text
        assert settled_runs == []
        assert conversations.get_conversation(watcher.session_id).live_status == "running"
        assert tasks.get(watcher.id).state == "active"
        assert tasks.get_run(continued_start.id).status == "starting"
        assert (
            tasks.transition_starting_run(
                continued_start,
                now=time.time,
                status="succeeded",
                conversation_id=watcher.session_id,
            )
            is not None
        )
    elif crash == "no_watcher":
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
        stopped = RuntimeError("the server stopped")
        _crash_once(monkeypatch, app.state.factory, "slack_manager_teardown", stopped)
        assert (await _repair(client, project, binding)).status_code == 409
        assert _binding_payload(app, project, binding["id"])["slack_recovery"]["complete"]
        assert tasks.get(watcher.id) is not None
    elif crash == "after_delete":
        monkeypatch.setattr(tasks, "_deleted_task_purge_batch_size", 2)
        for index in range(5):
            tasks.create_run(uuid.uuid4().hex, watcher.id, "succeeded", index)
        old_runs = len(tasks.list_runs(watcher.id)[0])
        stopped = OmnigentError("the server stopped", code=ErrorCode.CONFLICT)
        _crash_once(monkeypatch, tasks, "create", stopped)
        assert (await _repair(client, project, binding)).status_code == 409
        assert tasks.get(watcher.id).state == "deleted"
        assert len(tasks.list_runs(watcher.id)[0]) == old_runs - 2
        assert _watchers(app, project, binding["id"], owner) == []
    else:
        repaired = await _repair(client, project, binding)
        assert repaired.status_code == 200, repaired.text
        first = tasks.get(repaired.json()["manager_task_id"])
    if crash in ("mid_start", "after_attach"):
        reached, release = asyncio.Event(), asyncio.Event()
        point = "before_register" if crash == "mid_start" else "after_bind"
        launches = _Launches(app, fake, park=(point, reached, release))
        monkeypatch.setattr(sessions, "_run_managed_launch", launches)
        tasks.initialize_next_run_at(first, int(time.time()))
        firing = asyncio.create_task(
            _fire_claimed(
                app, first, fake=fake, startup=FakeStartupInputs(), registration_timeout_s=30
            )
        )
        await asyncio.wait_for(reached.wait(), 30)
        # A saved session shows Starting until its sandbox binds, and Active once it has.
        shown = (await _shown(client, project, binding["id"]))["manager_state"]
        assert shown == ("starting" if crash == "mid_start" else "active")
        firing.cancel()
        await asyncio.gather(firing, return_exceptions=True)
    elif crash == "paused_by_old_replica":
        # An old replica's poll pauses a watcher it sees with no session, recording no failure.
        tasks.update(first.id, state="paused")
    elif crash == "bound_never_replied":
        first, _prompt = await _deliver(app, first.id, fake, monkeypatch)
        # It never replies, resends the record's refusals (one sent, one unknown), and has
        # its own resends of the record's sent and unknown titles refused.
        refused = json.dumps({"error": "Session message refused", "delivery": "refused"})
        app.state.factory.conversation_store.append(
            first.session_id,
            [
                *_send("call_resent", facts["failed"], json.dumps({"queued": True})),
                *_send("call_resent_unknown", facts["rejected"], None),
                *_send("call_refused_after_sent", facts["sent"], refused),
                *_send("call_refused_after_unknown", facts["unknown"], refused),
            ],
        )
        _finish_runs(app, first.id)
    elif crash == "replacement_gone":
        # The replacement is gone, so the next Repair can only reuse the first watcher's record.
        tasks.delete(first.id)
    await _restart(app)
    if crash in ("mid_start", "after_attach"):
        # An unaccepted first prompt with a start still in flight answers "already starting".
        held = await _repair(client, project, binding)
        assert held.status_code == 409 and "already starting" in held.text
        await _recover(app, first.id, fake)
    repaired = await _repair(client, project, binding)
    if crash == "hour_old_check":
        assert len(settled_runs) == len(in_flight_runs)
        assert all(run.status == "running" and run.error is None for run in settled_runs)
    assert repaired.status_code == 200, repaired.text
    residual = repaired.json()["manager_residual"]
    [current] = _watchers(app, project, binding["id"], owner)
    replacement, prompt = await _deliver(app, current.id, fake, monkeypatch)
    await _drain_managed_launches()
    assert [task.id for task in _watchers(app, project, binding["id"], owner)] == [current.id]
    for old in [watcher] + ([first] if first is not None else []):
        retired = tasks.get(old.id)
        assert retired is None or retired.state == "deleted"
        assert _sandbox_id_under(app, old) in (None, *fake.terminated)
    assert "sb-lead" not in fake.terminated
    assert _sandbox_id_under(app, replacement) not in fake.terminated
    assert "<omnigent-slack-recovery>" in prompt
    if crash == "no_watcher":
        assert residual.startswith("This is not a full recovery")
        assert "Slack threads:" not in prompt.split("<omnigent-slack-recovery>")[1]
    else:
        _assert_full_record(prompt, residual, facts, resent=crash == "bound_never_replied")
    if crash in ("bound_never_replied", "replacement_gone"):
        assert "may be forwarded again" in residual
    # First prompt accepted: the marker is cleared, so later polls carry no record.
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
        assert "Connection forwarding is not available" in stale.text
        assert len(_lead_inputs(app, project)) == 2
    finally:
        await runner.aclose()


# Guards that Repair stops the sandbox of the row it checked, even once that row is purged;
# a reviewer misses it because the re-read just before retirement looks like the same row.
@pytest.mark.asyncio
async def test_repair_stops_the_checked_watchers_sandbox_after_its_row_is_purged(
    make: Any,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The old watcher's row goes after Repair saves its record and before it is retired."""
    fake = _fake_launcher()
    app, client, project, binding, watcher = await _old_watcher(make, fake, monkeypatch)
    tasks, beta = app.state.scheduled_task_store, app.state.factory.beta
    sandbox = _sandbox_id_under(app, watcher)
    write = beta.update_claim_metadata
    purged: list[Any] = []

    def purge_after_the_record(*args: Any, **kwargs: Any) -> Any:
        written = write(*args, **kwargs)
        if "slack_recovery" in args[3]:
            monkeypatch.setattr(beta, "update_claim_metadata", write)
            tasks.delete(watcher.id)
            purged.append(tasks.get(watcher.id))
        return written

    monkeypatch.setattr(beta, "update_claim_metadata", purge_after_the_record)
    repaired = await _repair(client, project, binding)
    assert repaired.status_code == 200, repaired.text
    assert purged == [None]
    assert sandbox is not None and sandbox in fake.terminated


# Guards that every refusal comes before any write and leaves the old watcher polling; a
# reviewer would miss it because each refusal is raised at a different step of Repair.
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("damage", "status", "says"),
    [
        ("malformed", 409, "Unlink, then link the channel again"),
        ("over_cap", 409, "Unlink, then link the channel again"),
        ("truncated", 409, "Unlink, then link the channel again"),
        ("missing_field", 409, "Unlink, then link the channel again"),
        ("bad_entry", 409, "Unlink, then link the channel again"),
        ("bad_timestamp", 409, "Unlink, then link the channel again"),
        ("missing_checkpoint", 409, "Unlink, then link the channel again"),
        ("garbled_checkpoint", 409, "Unlink, then link the channel again"),
        ("bad_date", 409, "Unlink, then link the channel again"),
        ("future_date", 409, "Unlink, then link the channel again"),
        ("deep_nesting", 409, "Unlink, then link the channel again"),
        # The bound watcher's first prompt is unaccepted; the startup guard wins.
        ("young_check", 409, "already starting"),
        ("unnamed_poll", 409, "still running"),
        ("not_stopped", 409, "hasn't stopped"),
        ("other_replica", 400, "wrong_replica"),
    ],
)
async def test_an_unreadable_record_keeps_the_old_watcher_and_deletes_nothing(
    make: Any,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    damage: str,
    status: int,
    says: str,
) -> None:
    from omnigent.factory.beta.slack_recovery import RECOVERY_PAGE_ITEMS

    fake = _fake_launcher()
    app, client, project, binding, watcher = await _old_watcher(make, fake, monkeypatch)
    tasks = app.state.scheduled_task_store
    conversations = app.state.factory.conversation_store
    damaged_threads = {
        "malformed": "Slack threads: [{oops",
        "missing_field": "",
        "bad_entry": "Slack threads: [1]",
        "bad_timestamp": 'Slack threads: [{"thread_ts":"invalid","through":"1700000000.000001"}]',
        "bad_date": "Slack threads: []",
        "future_date": "Slack threads: []",
        "deep_nesting": "Slack threads: " + "[" * 10_000,
    }
    if damage in damaged_threads:
        checkpoint = {"bad_date": "2026-02-31T00:00:00Z", "future_date": _iso(-3600)}.get(
            damage, _iso(60)
        )
        conversations.append(
            watcher.session_id,
            [_message("assistant", f"CHECKED_THROUGH: {checkpoint}\n{damaged_threads[damage]}")],
        )
    elif damage in ("missing_checkpoint", "garbled_checkpoint"):
        _seed_record(app, watcher.session_id)
        text = "Slack threads: []"
        if damage == "garbled_checkpoint":
            text += "\nCHECKED_THROUGH: unreadable"
        conversations.append(watcher.session_id, [_message("assistant", text)])
    elif damage == "over_cap":
        threads = [{"thread_ts": _ts(5000 + n), "through": _ts(100)} for n in range(11)]
        _seed_record(app, watcher.session_id, threads=threads)
    elif damage == "truncated":
        _seed_record(app, watcher.session_id)
        conversations.append(
            watcher.session_id, [_message("user", "Poll Slack.")] * RECOVERY_PAGE_ITEMS
        )
    else:
        stuck = damage in ("not_stopped", "other_replica")
        session_id = None if damage == "unnamed_poll" else watcher.session_id
        began = int(time.time()) - (20 * 60 if stuck else 60)
        tasks.create_run(
            uuid.uuid4().hex, watcher.id, "running", began, conversation_id=session_id
        )
        if stuck:
            conversations.set_session_live_status(watcher.session_id, "running")
    if damage == "not_stopped":

        async def interrupt_ignored(_request: Any, _session_id: str, **_kwargs: Any) -> None:
            return None

        monkeypatch.setattr(app.state, "session_interrupt", interrupt_ignored, raising=False)
    elif damage == "other_replica":
        # The watcher's runner and its live host are connected to another replica.
        conversations.set_runner_id(watcher.session_id, "runner_elsewhere")
        host_id = conversations.get_conversation(watcher.session_id).host_id
        app.state.host_store.upsert_on_connect(host_id, "stub", watcher.user_id, managed_token="t")
    refused = await _repair(client, project, binding)
    assert refused.status_code == status, refused.text
    assert says in refused.text
    if damage in ("young_check", "not_stopped"):
        assert _binding_payload(app, project, binding["id"])["manager_initializing"] == watcher.id
    assert tasks.get(watcher.id).state == "active"
    assert _binding_payload(app, project, binding["id"])["manager_task_id"] == watcher.id
    assert _binding_payload(app, project, binding["id"]).get("slack_recovery") is None
    assert fake.terminated == []


# Guards a Resume landing inside Repair's held operation; a reviewer misses the deferred sync.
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


# Guards a Resume after the held create's last sync; a reviewer misses the deferred sync.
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

    def resume_after_held_sync(factory: Any, target: Any, **kwargs: Any) -> Any:
        result = synchronize(factory, target, **kwargs)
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
