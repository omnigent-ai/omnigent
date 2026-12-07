"""The assistant mailbox's doorbell sweeper and delivery notices, against a real store.

The ring, the busy check and the assistant-session seam are fakes with explicit
inputs; the clock is shared by the store and the sweeper so each test steps time.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any

import pytest

from omnigent.entities.assistant_mail import MailSender
from omnigent.server import assistant_mailbox as mailbox_module
from omnigent.server.assistant_mailbox import (
    BUSY_RECHECK_SECONDS,
    MAX_RINGS,
    NO_SESSION_RECHECK_SECONDS,
    RE_RING_AFTER_SECONDS,
    UNREACHABLE_PROBE_SECONDS,
    AssistantMailbox,
    make_runner_ring,
)
from omnigent.server.assistant_sessions import NoAssistantSessions
from omnigent.stores.assistant_mail_store import MESSAGE_DEBOUNCE_SECONDS, AssistantMailStore

_OWNER = "alice@example.com"
_OTTO = "a" * 32
_LEAD = "1" * 32


class _Clock:
    def __init__(self) -> None:
        self.now = 2_000_000

    def __call__(self) -> int:
        return self.now


@dataclass
class _Sessions:
    owners: dict[str, str] = field(default_factory=lambda: {_OWNER: _OTTO})

    def session_for(self, owner_user_id: str) -> str | None:
        return self.owners.get(owner_user_id)

    def owner_of(self, session_id: str, *, include_former: bool = False) -> str | None:
        del include_former
        return next((o for o, s in self.owners.items() if s == session_id), None)


@dataclass
class _Bell:
    """Records rings; answers with ``accept`` and reports ``busy``."""

    accept: bool = True
    busy: bool = False
    rings: list[tuple[str, str]] = field(default_factory=list)

    async def ring(self, session_id: str, owner: str) -> bool:
        self.rings.append((session_id, owner))
        return self.accept

    async def is_busy(self, session_id: str) -> bool:
        del session_id
        return self.busy


def _take(store: AssistantMailStore, owner: str = _OWNER) -> Any:
    """Read the mailbox and acknowledge what came back, as the assistant does."""
    read = store.read(owner)
    store.read(owner, since=read.next_since)
    return read


@pytest.fixture()
def clock() -> _Clock:
    return _Clock()


@pytest.fixture()
def store(db_uri: str, clock: _Clock) -> AssistantMailStore:
    return AssistantMailStore(db_uri, clock=clock)


@pytest.fixture()
def bell() -> _Bell:
    return _Bell()


def _mailbox(
    store: AssistantMailStore, bell: _Bell, clock: _Clock, sessions: Any = None
) -> AssistantMailbox:
    installed = _Sessions() if sessions is None else sessions
    return AssistantMailbox(
        store,
        sessions=lambda: installed,
        ring=bell.ring,
        is_busy=bell.is_busy,
        clock=clock,
    )


@pytest.fixture()
def mailbox(store: AssistantMailStore, bell: _Bell, clock: _Clock) -> AssistantMailbox:
    return _mailbox(store, bell, clock)


async def test_agent_messages_ring_once_after_the_debounce(
    mailbox: AssistantMailbox, bell: _Bell, clock: _Clock
) -> None:
    await mailbox.deliver_inbound(_OWNER, _LEAD, "one")
    clock.now += 30
    await mailbox.deliver_inbound(_OWNER, _LEAD, "two")
    await mailbox.tick()
    assert bell.rings == []

    clock.now += MESSAGE_DEBOUNCE_SECONDS - 30
    await mailbox.tick()
    await mailbox.tick()
    assert bell.rings == [(_OTTO, _OWNER)]


async def test_a_busy_assistant_is_not_rung_until_idle(
    mailbox: AssistantMailbox, store: AssistantMailStore, bell: _Bell, clock: _Clock
) -> None:
    bell.busy = True
    await mailbox.notice_undelivered(_OWNER, target_session_id=_LEAD, pending_id="pending_1")
    await mailbox.tick()
    state = store.doorbell(_OWNER)
    assert bell.rings == [] and state is not None
    # Holding while busy is not an attempt.
    assert (state.ring_attempts, state.ring_due_at) == (0, clock.now + BUSY_RECHECK_SECONDS)

    bell.busy = False
    clock.now += BUSY_RECHECK_SECONDS
    await mailbox.tick()
    assert bell.rings == [(_OTTO, _OWNER)]


async def test_one_ring_in_flight_until_the_assistant_reads(
    mailbox: AssistantMailbox, store: AssistantMailStore, bell: _Bell, clock: _Clock
) -> None:
    await mailbox.notice_undelivered(_OWNER, target_session_id=_LEAD, pending_id="pending_1")
    await mailbox.tick()
    assert len(bell.rings) == 1

    # More mail while the ring is unread doesn't ring again.
    await mailbox.notice_undelivered(_OWNER, target_session_id=_LEAD, pending_id="pending_2")
    clock.now += 60
    await mailbox.tick()
    assert len(bell.rings) == 1

    read = _take(store)
    assert len(read.mail) == 2
    # Mail after the read rings straight away again.
    await mailbox.notice_undelivered(_OWNER, target_session_id=_LEAD, pending_id="pending_3")
    await mailbox.tick()
    assert len(bell.rings) == 2


async def test_unread_rings_are_retried_then_the_assistant_is_unreachable(
    mailbox: AssistantMailbox, store: AssistantMailStore, bell: _Bell, clock: _Clock
) -> None:
    await mailbox.notice_undelivered(_OWNER, target_session_id=_LEAD, pending_id="pending_1")
    await mailbox.tick()
    for wait in RE_RING_AFTER_SECONDS[:-1]:
        clock.now += wait - 1
        await mailbox.tick()
        clock.now += 1
        await mailbox.tick()
    assert len(bell.rings) == MAX_RINGS
    assert await mailbox.needs_you(_OWNER) == []

    clock.now += RE_RING_AFTER_SECONDS[-1]
    await mailbox.tick()
    assert len(bell.rings) == MAX_RINGS
    (item,) = await mailbox.needs_you(_OWNER)
    assert (item["id"], item["kind"], item["title"], item["waiting_since"], item["href"]) == (
        "assistant_unreachable",
        "unreachable",
        "Otto couldn't be reached",
        clock.now,
        "/otto",
    )
    assert item["refs"] == {"session": _OTTO}

    # A probe rings once an hour while unreachable; a read clears the item.
    clock.now += UNREACHABLE_PROBE_SECONDS
    await mailbox.tick()
    assert len(bell.rings) == MAX_RINGS + 1
    assert await mailbox.needs_you(_OWNER) != []
    _take(store)
    assert await mailbox.needs_you(_OWNER) == []


async def test_a_refused_ring_counts_and_is_retried(
    mailbox: AssistantMailbox, store: AssistantMailStore, bell: _Bell, clock: _Clock
) -> None:
    bell.accept = False
    await mailbox.notice_undelivered(_OWNER, target_session_id=_LEAD, pending_id="pending_1")
    await mailbox.tick()
    state = store.doorbell(_OWNER)
    assert state is not None
    assert (state.ring_attempts, state.ring_started_at) == (1, None)
    assert state.ring_due_at == clock.now + RE_RING_AFTER_SECONDS[0]


async def test_a_ring_that_raises_is_an_unanswered_ring(
    store: AssistantMailStore, clock: _Clock
) -> None:
    async def broken(session_id: str, owner: str) -> bool:
        raise RuntimeError("no runner")

    async def idle(session_id: str) -> bool:
        return False

    installed = _Sessions()
    mailbox = AssistantMailbox(
        store, sessions=lambda: installed, ring=broken, is_busy=idle, clock=clock
    )
    await mailbox.notice_undelivered(_OWNER, target_session_id=_LEAD, pending_id="pending_1")
    await mailbox.tick()
    state = store.doorbell(_OWNER)
    assert state is not None and state.ring_attempts == 1


async def test_without_an_assistant_session_nothing_rings(
    store: AssistantMailStore, bell: _Bell, clock: _Clock
) -> None:
    mailbox = _mailbox(store, bell, clock, sessions=NoAssistantSessions())
    await mailbox.notice_undelivered(_OWNER, target_session_id=_LEAD, pending_id="pending_1")
    await mailbox.tick()
    state = store.doorbell(_OWNER)
    assert bell.rings == [] and state is not None
    assert (state.ring_attempts, state.ring_due_at) == (0, clock.now + NO_SESSION_RECHECK_SECONDS)


async def test_two_replicas_ring_a_mailbox_once(
    store: AssistantMailStore, bell: _Bell, clock: _Clock
) -> None:
    first, second = _mailbox(store, bell, clock), _mailbox(store, bell, clock)
    await first.notice_undelivered(_OWNER, target_session_id=_LEAD, pending_id="pending_1")
    await asyncio.gather(first.tick(), second.tick())
    assert len(bell.rings) == 1


async def test_a_missed_reply_deadline_writes_one_notice_and_rings(
    mailbox: AssistantMailbox, store: AssistantMailStore, bell: _Bell, clock: _Clock
) -> None:
    send = store.record_send(
        _OWNER,
        target_session_id=_LEAD,
        text="Status?",
        person_spoke_at=None,
        expects_reply=True,
        reply_within=3600,
        target=MailSender(session_id=_LEAD, name="acme Lead"),
    )
    clock.now += 3600
    await mailbox.tick()
    await mailbox.tick()
    (notice,) = _take(store).mail
    assert (notice.kind, notice.reason, notice.thread_id) == ("notice", "no_reply", send.thread_id)
    assert notice.text.startswith("No reply yet from acme Lead")
    assert "Nothing was resent" in notice.text
    assert bell.rings == [(_OTTO, _OWNER)]


async def test_held_messages_do_not_ring(
    mailbox: AssistantMailbox, store: AssistantMailStore, bell: _Bell, clock: _Clock
) -> None:
    from omnigent.entities.assistant_mail import SENDER_MESSAGES_PER_HOUR

    for _ in range(SENDER_MESSAGES_PER_HOUR):
        await mailbox.deliver_inbound(_OWNER, _LEAD, "x")
    _take(store)
    held = await mailbox.deliver_inbound(_OWNER, _LEAD, "one too many")
    assert held.held
    clock.now += MESSAGE_DEBOUNCE_SECONDS
    await mailbox.tick()
    assert bell.rings == []


async def test_the_runner_ring_sends_a_hidden_doorbell_as_the_owner(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from omnigent.server.routes import sessions as routes

    sent: list[dict[str, Any]] = []
    conv = SimpleNamespace(id=_OTTO, archived=False, agent_id="agent")

    async def connected(**kwargs: Any) -> tuple[object, Any]:
        assert kwargs["unattended"] is True
        return object(), conv

    initialized_with: list[Any] = []

    async def initialized(*args: Any, **kwargs: Any) -> None:
        initialized_with.append(kwargs.get("credentials_state"))

    async def dispatch(session_id: str, _conv: Any, event: Any, *args: Any, **kwargs: Any) -> Any:
        sent.append({"event": event, **kwargs})
        return SimpleNamespace(accepted=True)

    async def allow(*args: Any, **kwargs: Any) -> None:
        return None

    monkeypatch.setattr(routes, "ensure_runner_connected", connected)
    monkeypatch.setattr(routes, "_ensure_runner_session_initialized", initialized)
    monkeypatch.setattr(routes, "_dispatch_session_event_to_runner", dispatch)
    monkeypatch.setattr(routes, "_evaluate_input_policy", allow)
    conversations = SimpleNamespace(get_conversation=lambda session_id: conv)
    app_state = SimpleNamespace()
    ring = make_runner_ring(
        app_state=app_state,
        conversation_store=conversations,
        agent_store=object(),
        runner_router=None,
        file_store=None,
        artifact_store=None,
    )

    assert await ring(_OTTO, _OWNER)
    # The ring re-sends session-init with the server's state, so it carries the credential.
    assert initialized_with == [app_state]
    (call,) = sent
    assert call["event"].data["is_meta"] is True
    assert call["event"].data["content"][0]["text"] == mailbox_module.DOORBELL_TEXT
    assert call["created_by"] == _OWNER

    async def deny(*args: Any, **kwargs: Any) -> dict[str, str]:
        return {"reason": "budget spent"}

    monkeypatch.setattr(routes, "_evaluate_input_policy", deny)
    assert not await ring(_OTTO, _OWNER)
    assert len(sent) == 1


@pytest.mark.parametrize(
    ("live_status", "pending", "age", "busy"),
    [
        ("running", 0, 30, True),
        # A turn that hasn't changed in ten minutes is taken as a stale status.
        ("running", 0, mailbox_module.BUSY_STALE_SECONDS, False),
        # An open approval or question always holds, however old.
        ("idle", 1, 10 * mailbox_module.BUSY_STALE_SECONDS, True),
        ("idle", 0, 30, False),
    ],
)
async def test_the_busy_check_holds_for_turns_and_open_prompts(
    live_status: str, pending: int, age: int, busy: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.server.routes._sessions import helpers

    monkeypatch.setattr(helpers, "_session_status_from_cache", lambda sid, status: status)
    now = 5_000_000
    activity = SimpleNamespace(
        live_status=live_status,
        pending_elicitation_count=pending,
        runner_id="runner",
        updated_at=now - age,
    )
    conversations = SimpleNamespace(get_session_activity=lambda ids: {_OTTO: activity})
    is_busy = mailbox_module.make_session_busy_check(conversations, clock=lambda: now)
    assert await is_busy(_OTTO) is busy


async def test_a_ring_that_outlasts_its_timeout_counts_and_ends_in_its_claim(
    store: AssistantMailStore, clock: _Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A slow wake can't outlive the claim, so a second replica can't ring beside it."""
    monkeypatch.setattr(mailbox_module, "RING_TIMEOUT_SECONDS", 0.05)

    async def hang(session_id: str, owner: str) -> bool:
        await asyncio.sleep(5)
        return True

    async def idle(session_id: str) -> bool:
        return False

    installed = _Sessions()
    mailbox = AssistantMailbox(
        store, sessions=lambda: installed, ring=hang, is_busy=idle, clock=clock
    )
    await mailbox.notice_undelivered(_OWNER, target_session_id=_LEAD, pending_id="pending_1")
    await mailbox.tick()
    state = store.doorbell(_OWNER)
    assert state is not None
    assert (state.ring_attempts, state.ring_started_at) == (1, None)
    assert mailbox_module.CLAIM_LEASE_SECONDS > mailbox_module.RING_TIMEOUT_SECONDS


async def test_a_session_busy_by_the_time_its_runner_wakes_is_held_not_counted(
    store: AssistantMailStore, clock: _Clock
) -> None:
    async def turned_busy(session_id: str, owner: str) -> bool:
        raise mailbox_module.RingDeferred(session_id)

    async def idle(session_id: str) -> bool:
        return False

    installed = _Sessions()
    mailbox = AssistantMailbox(
        store, sessions=lambda: installed, ring=turned_busy, is_busy=idle, clock=clock
    )
    await mailbox.notice_undelivered(_OWNER, target_session_id=_LEAD, pending_id="pending_1")
    await mailbox.tick()
    state = store.doorbell(_OWNER)
    assert state is not None
    assert (state.ring_attempts, state.ring_due_at) == (0, clock.now + BUSY_RECHECK_SECONDS)


async def test_the_runner_ring_checks_busy_again_before_sending(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from omnigent.server.routes import sessions as routes

    sent: list[Any] = []
    conv = SimpleNamespace(id=_OTTO, archived=False, agent_id=None)

    async def connected(**kwargs: Any) -> tuple[object, Any]:
        return object(), conv

    async def initialized(*args: Any, **kwargs: Any) -> None:
        return None

    async def dispatch(*args: Any, **kwargs: Any) -> Any:
        sent.append(args)
        return SimpleNamespace(accepted=True)

    async def busy(session_id: str) -> bool:
        return True

    monkeypatch.setattr(routes, "ensure_runner_connected", connected)
    monkeypatch.setattr(routes, "_ensure_runner_session_initialized", initialized)
    monkeypatch.setattr(routes, "_dispatch_session_event_to_runner", dispatch)
    ring = make_runner_ring(
        app_state=None,
        conversation_store=SimpleNamespace(get_conversation=lambda session_id: conv),
        agent_store=None,
        runner_router=None,
        file_store=None,
        artifact_store=None,
        is_busy=busy,
    )
    with pytest.raises(mailbox_module.RingDeferred):
        await ring(_OTTO, _OWNER)
    assert sent == []


async def test_the_needs_you_list_reads_unreachable_from_the_mailbox(
    mailbox: AssistantMailbox, store: AssistantMailStore, bell: _Bell, clock: _Clock
) -> None:
    from omnigent.server.needs_you import NeedsYouInputs, read_unreachable

    def inputs(mail: AssistantMailStore | None) -> NeedsYouInputs:
        return NeedsYouInputs(
            user_id=_OWNER,
            projects={},
            factory_running_ids=frozenset(),
            factory=None,
            ticket_store=SimpleNamespace(human_requests=lambda **_: {"data": []}),  # type: ignore[arg-type]
            conversation_store=None,  # type: ignore[arg-type]
            assistant_mail=mail,
        )

    bell.accept = False
    await mailbox.notice_undelivered(_OWNER, target_session_id=_LEAD, pending_id="pending_1")
    for wait in (0, *RE_RING_AFTER_SECONDS):
        clock.now += wait
        await mailbox.tick()

    (item,) = read_unreachable(inputs(store)).items
    assert (item.id, item.kind, item.title, item.href) == (
        "assistant_unreachable",
        "unreachable",
        "Otto couldn't be reached",
        "/otto",
    )
    assert read_unreachable(inputs(None)).items == []


async def test_mark_told_records_rows_the_assistant_told_the_person_about(
    mailbox: AssistantMailbox, store: AssistantMailStore
) -> None:
    told = await mailbox.deliver_inbound(_OWNER, _LEAD, "Shipped")
    untold = await mailbox.deliver_inbound(_OWNER, _LEAD, "FYI")
    send = store.record_send(_OWNER, target_session_id=_LEAD, text="x", person_spoke_at=None)

    assert await mailbox.mark_told(_OWNER, [told.seq, send.seq, 999]) == 1
    assert store.get(_OWNER, told.seq).told == "told"  # type: ignore[union-attr]
    assert store.get(_OWNER, untold.seq).told is None  # type: ignore[union-attr]
    # Another owner's rows are never marked.
    assert await mailbox.mark_told("bob@example.com", [untold.seq]) == 0


async def test_a_reminder_arrives_on_time_while_the_host_is_offline(
    store: AssistantMailStore, clock: _Clock
) -> None:
    """Regression: the host is asleep at deliver_at. The reminder is in Needs you on
    time anyway; once the host is back there's exactly one answered ring; nothing is
    duplicated."""
    host = {"online": False}
    answered: list[int] = []

    async def ring(session_id: str, owner: str) -> bool:
        if not host["online"]:
            return False
        answered.append(clock.now)
        return True

    async def idle(session_id: str) -> bool:
        return False

    async def on_host(session_id: str) -> str | None:
        return "host-1"

    installed = _Sessions()
    mailbox = AssistantMailbox(
        store,
        sessions=lambda: installed,
        ring=ring,
        is_busy=idle,
        session_host=on_host,
        clock=clock,
    )
    reminder, _ = await mailbox.remind(
        _OWNER, text="Review the design\nIt's in Files", deliver_at=clock.now + 3600
    )
    assert await mailbox.needs_you(_OWNER) == []

    # Due, with the host asleep and no sweep run yet: the item is there on time.
    clock.now += 3600
    (item,) = await mailbox.needs_you(_OWNER)
    assert (item["id"], item["kind"], item["title"], item["waiting_since"]) == (
        f"reminder:{reminder.seq}",
        "reminder",
        "Review the design",
        clock.now,
    )
    assert (item["href"], item["refs"]) == ("/otto", {"mail_seq": str(reminder.seq)})
    # Rings while the host sleeps aren't answered and add nothing.
    await mailbox.tick()
    clock.now += RE_RING_AFTER_SECONDS[0]
    await mailbox.tick()
    assert answered == []
    assert len(await mailbox.needs_you(_OWNER)) == 1

    # The host comes back: one ring at once, and no second while it's unread.
    clock.now += 120
    host["online"] = True
    await mailbox.host_connected(_OWNER, "host-1")
    await mailbox.tick()
    for _ in range(3):
        clock.now += 60
        await mailbox.tick()
    assert answered == [clock.now - 180]

    # Otto reads and acknowledges it once; the person still sees one item until done.
    (mail,) = store.read(_OWNER).mail
    store.read(_OWNER, since=mail.seq)
    assert (mail.kind, mail.seq, mail.text) == ("reminder", reminder.seq, reminder.text)
    assert store.read(_OWNER).mail == []
    clock.now += max(RE_RING_AFTER_SECONDS) * 2
    await mailbox.tick()
    assert len(answered) == 1
    assert [i["id"] for i in await mailbox.needs_you(_OWNER)] == [f"reminder:{reminder.seq}"]
    store.resolve_reminder(_OWNER, reminder.seq, "done")
    assert await mailbox.needs_you(_OWNER) == []


async def test_a_reconnect_rings_only_for_the_assistants_own_host(
    store: AssistantMailStore, bell: _Bell, clock: _Clock
) -> None:
    async def on_host(session_id: str) -> str | None:
        return "host-1"

    installed = _Sessions()
    mailbox = AssistantMailbox(
        store,
        sessions=lambda: installed,
        ring=bell.ring,
        is_busy=bell.is_busy,
        session_host=on_host,
        clock=clock,
    )
    bell.accept = False
    await mailbox.notice_undelivered(_OWNER, target_session_id=_LEAD, pending_id="pending_1")
    await mailbox.tick()
    assert len(bell.rings) == 1

    clock.now += 30
    await mailbox.host_connected(_OWNER, "another-host")
    await mailbox.host_connected(None, "host-1")
    await mailbox.tick()
    assert len(bell.rings) == 1
    await mailbox.host_connected(_OWNER, "host-1")
    await mailbox.tick()
    assert len(bell.rings) == 2


async def test_the_needs_you_list_reads_due_reminders_from_the_mailbox(
    mailbox: AssistantMailbox, store: AssistantMailStore, clock: _Clock
) -> None:
    from omnigent.server.needs_you import NeedsYouInputs, read_reminders

    inputs = NeedsYouInputs(
        user_id=_OWNER,
        projects={},
        factory_running_ids=frozenset(),
        factory=None,
        ticket_store=None,  # type: ignore[arg-type]
        conversation_store=None,  # type: ignore[arg-type]
        assistant_mail=store,
    )
    reminder, _ = await mailbox.remind(
        _OWNER, text="Review the design", deliver_at=clock.now + 600
    )
    assert read_reminders(inputs).items == []
    clock.now += 600
    (item,) = read_reminders(inputs).items
    assert (item.id, item.kind, item.title, item.waiting_since) == (
        f"reminder:{reminder.seq}",
        "reminder",
        "Review the design",
        clock.now,
    )
    assert item.refs == {"mail_seq": str(reminder.seq)}
    store.resolve_reminder(_OWNER, reminder.seq, "done")
    assert read_reminders(inputs).items == []


async def test_a_stuck_brief_and_nudge_sweep_never_holds_a_doorbell(
    store: AssistantMailStore, bell: _Bell, clock: _Clock, mailbox: AssistantMailbox
) -> None:
    @dataclass
    class _Suggestions:
        started: asyncio.Event = field(default_factory=asyncio.Event)

        async def sweep(self) -> None:
            self.started.set()
            await asyncio.Event().wait()

    suggestions = _Suggestions()
    mailbox.suggestions = suggestions  # type: ignore[assignment]
    store.append_notice(_OWNER, reason="refused", text="Send refused", dedupe_key="refused:1")
    mailbox.start()
    try:
        await asyncio.wait_for(suggestions.started.wait(), timeout=5)
        await asyncio.wait_for(mailbox.tick(), timeout=5)
    finally:
        await mailbox.stop()

    assert bell.rings[-1] == (_OTTO, _OWNER)
