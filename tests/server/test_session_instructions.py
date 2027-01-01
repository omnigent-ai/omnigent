"""Session init carries providers' text to the runner, which keeps launch and update text."""

from __future__ import annotations

import asyncio
import json
import threading
from collections.abc import Callable
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from pydantic import create_model

from omnigent.entities import Conversation
from omnigent.runner.session_init_protocol import (
    SESSION_INIT_PAYLOAD_KEY,
    RunnerSessionInitEnvelope,
    build_runner_session_init_payload,
    parse_runner_session_init_envelope,
)
from omnigent.server import session_instructions
from omnigent.server.session_instructions import (
    current_session_instructions,
    has_session_instructions_providers,
    register_session_instructions_provider,
    with_session_instructions,
)
from tests.server.helpers import create_test_agent


class _Provider:
    def __init__(self, answer: Callable[[], str | None]) -> None:
        self.answer = answer
        self.threads: list[int] = []

    def current_instructions(self, conversation: Conversation) -> str | None:
        self.threads.append(threading.get_ident())
        return self.answer()


_Register = Callable[[Callable[[], str | None]], _Provider]


@pytest.fixture
def register(monkeypatch: pytest.MonkeyPatch) -> _Register:
    """Register providers in a registry private to the test, so none outlives it."""
    monkeypatch.setattr(session_instructions, "_providers", [])

    def _register(answer: Callable[[], str | None]) -> _Provider:
        provider = _Provider(answer)
        register_session_instructions_provider(provider)
        return provider

    return _register


def _conversation() -> Conversation:
    return Conversation(
        id="conv_instr",
        created_at=10,
        updated_at=11,
        root_conversation_id="conv_instr",
        agent_id="agent_instr",
        runner_id="runner_instr",
        labels={"example": "value"},
    )


def test_registry_joins_providers_in_order_and_skips_failures(
    register: _Register, caplog: pytest.LogCaptureFixture
) -> None:
    assert not has_session_instructions_providers()

    register(lambda: "  First.  ")
    register(_raise)
    register(lambda: None)
    register(lambda: " \n ")
    unregister = register_session_instructions_provider(_Provider(lambda: "Second."))

    assert has_session_instructions_providers()
    assert current_session_instructions(_conversation()) == "First.\n\nSecond."
    assert "provider _Provider failed" in caplog.text
    unregister()
    unregister()  # A second call is harmless.
    assert current_session_instructions(_conversation()) == "First."


@pytest.mark.parametrize("paired_first", [True, False], ids=["paired-first", "plain-first"])
async def test_paired_and_plain_providers_keep_both_texts_on_failure(
    register: _Register, monkeypatch: pytest.MonkeyPatch, paired_first: bool
) -> None:
    """Both texts follow provider order, and a partial failure preserves both saved texts."""
    from omnigent.runner import session_instructions as runner_instructions

    class PairedProvider(_Provider):
        update_text = "Shared index."

        def current_instruction_texts(
            self, conversation: Conversation
        ) -> tuple[str | None, str | None]:
            return self.current_instructions(conversation), self.update_text

    paired = PairedProvider(lambda: "Checkpoint.\n\nShared index.")
    if paired_first:
        register_session_instructions_provider(paired)
    plain = register(lambda: "Plain guidance.")
    if not paired_first:
        register_session_instructions_provider(paired)
    for state in ("_latest", "_latest_update"):
        monkeypatch.setattr(runner_instructions, state, {})
    session = _conversation()
    payload = build_runner_session_init_payload(session, server_version="1.0")

    sent = await with_session_instructions(payload, session)
    envelope = parse_runner_session_init_envelope(sent)
    assert envelope is not None
    launches = ["Checkpoint.\n\nShared index.", "Plain guidance."]
    updates = ["Shared index.", "Plain guidance."]
    if not paired_first:
        launches.reverse()
        updates.reverse()
    launch_text, update_text = "\n\n".join(launches), "\n\n".join(updates)
    assert envelope.session_instructions == launch_text
    assert envelope.session_update_instructions == update_text
    runner_instructions.remember_session_instructions(
        session.id, envelope.session_instructions, envelope.session_update_instructions
    )

    plain.answer = _raise
    paired.answer = lambda: "New checkpoint.\n\nNew index."
    paired.update_text = "New index."
    failed = await with_session_instructions(payload, session)
    fields = failed[SESSION_INIT_PAYLOAD_KEY]
    assert isinstance(fields, dict)
    assert "session_instructions" not in fields
    assert "session_update_instructions" not in fields
    envelope = parse_runner_session_init_envelope(failed)
    assert envelope is not None
    runner_instructions.remember_session_instructions(
        session.id, envelope.session_instructions, envelope.session_update_instructions
    )
    assert runner_instructions.latest_session_instructions(session.id) == launch_text
    assert runner_instructions.latest_session_update_instructions(session.id) == update_text


def test_init_without_update_text_resends_checkpoint_changes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An older server's full text remains both launch and update text across checkpoints."""
    from omnigent.runner import session_instructions as runner_instructions

    for state in ("_latest", "_latest_update", "_given", "_pending"):
        monkeypatch.setattr(runner_instructions, state, {})
    session = _conversation()
    for launch_text in (
        "Project guidance.\n\n## Saved role working state\n\nEarlier checkpoint.",
        "Project guidance.\n\n## Saved role working state\n\nLatest checkpoint.",
    ):
        payload = build_runner_session_init_payload(session, server_version="1.0")
        init = payload[SESSION_INIT_PAYLOAD_KEY]
        assert isinstance(init, dict)
        init["session_instructions"] = launch_text
        assert "session_update_instructions" not in init
        envelope = parse_runner_session_init_envelope(payload)
        assert envelope is not None and envelope.session_update_instructions is None
        runner_instructions.remember_session_instructions(
            session.id, envelope.session_instructions, envelope.session_update_instructions
        )
        assert runner_instructions.latest_session_instructions(session.id) == launch_text
        assert runner_instructions.latest_session_update_instructions(session.id) == launch_text
        if "Earlier checkpoint." in launch_text:
            runner_instructions.remember_given_instructions(session.id, launch_text)
            assert runner_instructions.session_instructions_update(session.id) is None
    update = runner_instructions.session_instructions_update(session.id)
    assert update is not None and launch_text in update
    assert "Latest checkpoint." in update


async def test_without_a_provider_the_init_message_is_unchanged(register: _Register) -> None:
    """With no provider registered, with_session_instructions returns the message as it was.

    It awaits nothing, so it finishes on its first step and takes no store slot.
    """
    payload = build_runner_session_init_payload(_conversation(), server_version="1.0")
    envelope = payload[SESSION_INIT_PAYLOAD_KEY]
    assert isinstance(envelope, dict)
    # The envelope has every field except the ones server-side helpers add later
    # and the revision this caller did not pass.
    assert set(envelope) == set(RunnerSessionInitEnvelope.model_fields) - {
        "session_instructions",
        "session_update_instructions",
        "sdk_session_instructions",
        "session_skills",
        "execution_source",
        "agent_revision",
    }
    original = json.dumps(payload)

    # A semaphore with no free slot would make the call wait if it tried to take one.
    call = with_session_instructions(payload, _conversation(), store_slots=asyncio.Semaphore(0))
    with pytest.raises(StopIteration) as finished:
        call.send(None)
    assert finished.value.value is payload
    assert json.dumps(payload) == original


def _raise() -> str:
    raise RuntimeError("provider down")


@pytest.mark.parametrize(
    ("answers", "sent"),
    [
        ([_raise], None),
        ([lambda: None, lambda: " "], ""),
        ([_raise, lambda: "Project guidance."], None),
    ],
    ids=["failed-read-leaves-it", "no-text-clears-it", "failure-beside-text-leaves-it"],
)
async def test_reconnect_init_clears_only_on_a_successful_read(
    answers: list[Callable[[], str | None]],
    sent: str | None,
    register: _Register,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With a provider registered, the reconnect init sends "" to clear the runner's text.

    Any failed read leaves the field out, so the runner keeps its last complete text,
    and the skills offered with it.
    """
    from omnigent.runner import session_instructions as runner_instructions

    monkeypatch.setattr(runner_instructions, "_latest", {"conv_instr": "Earlier text."})
    monkeypatch.setattr(runner_instructions, "_latest_update", {"conv_instr": "Earlier text."})
    earlier_skills = frozenset({"setup-project"})
    monkeypatch.setattr(runner_instructions, "_latest_skills", {"conv_instr": earlier_skills})
    for answer in answers:
        register(answer)
    bodies: list[dict[str, Any]] = []
    async with _recording_runner(bodies) as runner:
        await _initializer(_conversation(), runner, monkeypatch)

    [body] = bodies
    assert body[SESSION_INIT_PAYLOAD_KEY].get("session_instructions", None) == sent
    assert ("session_instructions" in body[SESSION_INIT_PAYLOAD_KEY]) is (sent is not None)
    envelope = RunnerSessionInitEnvelope.model_validate(body[SESSION_INIT_PAYLOAD_KEY])
    runner_instructions.remember_session_instructions("conv_instr", envelope.session_instructions)
    runner_instructions.remember_session_skills("conv_instr", envelope.session_skills)
    kept = runner_instructions.latest_session_instructions("conv_instr")
    assert kept == ("Earlier text." if sent is None else None)
    kept_update = runner_instructions.latest_session_update_instructions("conv_instr")
    assert kept_update == ("Earlier text." if sent is None else None)
    kept_skills = runner_instructions.latest_session_skills("conv_instr")
    assert kept_skills == (earlier_skills if sent is None else frozenset())


class _SkillsDown(_Provider):
    """Has text, but can't list the skills it offers."""

    def current_skills(self, _conversation: Conversation) -> frozenset[str]:
        raise RuntimeError("skills down")


async def test_a_failed_skills_read_keeps_the_text_and_only_the_runner_s_skills(
    register: _Register, caplog: pytest.LogCaptureFixture
) -> None:
    """A Lead's first launch still gets its text when only the skills read fails."""
    register_session_instructions_provider(_SkillsDown(lambda: "Project guidance."))
    payload = build_runner_session_init_payload(_conversation(), server_version="1.0")

    sent = await with_session_instructions(payload, _conversation())

    envelope = sent[SESSION_INIT_PAYLOAD_KEY]
    assert isinstance(envelope, dict)
    assert envelope["session_instructions"] == "Project guidance."
    # Left out, so the runner keeps the skills it was offered before.
    assert "session_skills" not in envelope
    assert "couldn't list its skills" in caplog.text


def test_old_and_new_runners_parse_either_envelope() -> None:
    payload = build_runner_session_init_payload(_conversation(), server_version="1.0")
    envelope: Any = payload[SESSION_INIT_PAYLOAD_KEY]
    with_text = {
        **payload,
        SESSION_INIT_PAYLOAD_KEY: {
            **envelope,
            "session_instructions": "T.",
            "session_update_instructions": "U.",
        },
    }
    old_runner_envelope = create_model(
        "OldEnvelope",
        __config__=RunnerSessionInitEnvelope.model_config,
        **{
            name: (field.annotation, field)
            for name, field in RunnerSessionInitEnvelope.model_fields.items()
            if name not in {"session_instructions", "session_update_instructions"}
        },
    )

    old = old_runner_envelope.model_validate(with_text[SESSION_INIT_PAYLOAD_KEY])
    assert old.session_id
    assert "session_update_instructions" not in old.model_dump()
    assert parse_runner_session_init_envelope(with_text).session_update_instructions == "U."  # type: ignore[union-attr]
    assert parse_runner_session_init_envelope(with_text).session_instructions == "T."  # type: ignore[union-attr]
    assert parse_runner_session_init_envelope(payload).session_instructions is None  # type: ignore[union-attr]


def _recording_runner(bodies: list[dict[str, Any]]) -> httpx.AsyncClient:
    def record(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path == "/v1/sessions":
            bodies.append(json.loads(request.content))
        return httpx.Response(201, json={"status": "initialized"})

    return httpx.AsyncClient(transport=httpx.MockTransport(record), base_url="http://runner")


async def _ensure_initialized(
    conv: Conversation, runner: httpx.AsyncClient, monkeypatch: Any
) -> None:
    from omnigent.server.routes._sessions.orchestration import _ensure_runner_session_initialized

    monkeypatch.setattr(
        "omnigent.server.routes.sessions._publish_runner_recovered_status", AsyncMock()
    )
    await _ensure_runner_session_initialized(conv.id, conv, runner, Mock())


async def _initializer(conv: Conversation, runner: httpx.AsyncClient, monkeypatch: Any) -> None:
    from omnigent.server.runner_session_init import RunnerSessionInitializer

    registry = SimpleNamespace(get=lambda _runner_id: SimpleNamespace(generation=1))
    initializer = RunnerSessionInitializer(registry, server_version="1.0")  # type: ignore[arg-type]
    await initializer.initialize(conv, runner, timeout=10)


async def _bundled_child(conv: Conversation, runner: httpx.AsyncClient, monkeypatch: Any) -> None:
    from omnigent.server.routes._sessions import helpers

    monkeypatch.setattr(helpers, "_get_runner_client", AsyncMock(return_value=runner))
    await helpers._notify_runner_of_bundled_child(conv.id, "agent_instr", None, conversation=conv)


@pytest.mark.parametrize("site", [_ensure_initialized, _initializer, _bundled_child])
async def test_init_call_sites_carry_the_provider_text(
    site: Callable[..., Any], register: _Register, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each init call site sends the registered provider's text.

    test_no_provider_does_no_instructions_work_and_leaves_the_init_unchanged checks that
    the same call sites leave the field out when no provider is registered.
    """
    provider = register(lambda: "Project guidance.")
    bodies: list[dict[str, Any]] = []
    async with _recording_runner(bodies) as runner:
        await site(_conversation(), runner, monkeypatch)

    [body] = bodies
    assert body[SESSION_INIT_PAYLOAD_KEY]["session_instructions"] == "Project guidance."
    # The provider ran on a worker thread, not on the event loop's thread.
    assert provider.threads and threading.get_ident() not in provider.threads


@pytest.mark.parametrize("site", [_ensure_initialized, _initializer, _bundled_child])
async def test_no_provider_does_no_instructions_work_and_leaves_the_init_unchanged(
    site: Callable[..., Any], register: _Register, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With no provider registered, each init call site does no instructions work.

    It starts no thread and reads no provider, and it sends its message without a
    session_instructions field.
    """
    assert not has_session_instructions_providers()
    work: list[str] = []

    def no_thread(*_args: object, **_kwargs: object) -> object:
        work.append("worker thread")
        raise AssertionError("no provider is registered, so no thread should start")

    def no_read(_conversation: Conversation) -> tuple[str | None, bool]:
        work.append("provider read")
        raise AssertionError("no provider is registered, so nothing should be read")

    monkeypatch.setattr(session_instructions, "asyncio", SimpleNamespace(to_thread=no_thread))
    monkeypatch.setattr(session_instructions, "_read_providers", no_read)

    bodies: list[dict[str, Any]] = []
    async with _recording_runner(bodies) as runner:
        await site(_conversation(), runner, monkeypatch)

    [body] = bodies
    assert "session_instructions" not in body[SESSION_INIT_PAYLOAD_KEY]
    assert work == []


@pytest.mark.parametrize("registered", [False, True], ids=["no-provider", "provider"])
async def test_create_and_bind_init_messages_carry_text_only_with_a_provider(
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    registered: bool,
    register: _Register,
) -> None:
    from omnigent.server.routes import sessions as sessions_module

    provider = register(lambda: "Project guidance.") if registered else None
    bodies: list[dict[str, Any]] = []
    monkeypatch.setattr(sessions_module, "_ensure_runner_relay_ready", AsyncMock())
    monkeypatch.setattr(
        sessions_module, "_registered_runner_id", lambda _router, raw, *, user_id=None: raw
    )
    async with _recording_runner(bodies) as runner:
        monkeypatch.setattr(sessions_module, "_get_runner_client", AsyncMock(return_value=runner))
        agent = await create_test_agent(client)
        created = await client.post("/v1/sessions", json={"agent_id": agent["id"]})
        assert created.status_code == 201, created.text
        create_notifies = len(bodies)
        bound = await client.patch(
            f"/v1/sessions/{created.json()['id']}", json={"runner_id": "runner_bound"}
        )
        assert bound.status_code == 200, bound.text

    assert 0 < create_notifies < len(bodies), "create and bind each notify the runner"
    for body in bodies:
        envelope = body[SESSION_INIT_PAYLOAD_KEY]
        assert ("session_instructions" in envelope) is registered
        if provider is not None:
            assert envelope["session_instructions"] == "Project guidance."
    if provider is not None:
        assert threading.get_ident() not in provider.threads


class _ScopedProvider(_Provider):
    """A provider with its own cheap check of the sessions it applies to."""

    def __init__(
        self, answer: Callable[[], str | None], applies: Callable[[Conversation], bool]
    ) -> None:
        super().__init__(answer)
        self._applies = applies
        self.asked: list[str] = []

    def applies(self, conversation: Conversation) -> bool:
        self.asked.append(conversation.id)
        return self._applies(conversation)


def _thread_hops(monkeypatch: pytest.MonkeyPatch) -> list[Callable[..., Any]]:
    """Record the function each ``asyncio.to_thread`` call runs."""
    hops: list[Callable[..., Any]] = []
    real = asyncio.to_thread

    async def to_thread(func: Callable[..., Any], /, *args: Any, **kwargs: Any) -> Any:
        hops.append(func)
        return await real(func, *args, **kwargs)

    monkeypatch.setattr(asyncio, "to_thread", to_thread)
    return hops


def _cant_tell(_conversation: Conversation) -> bool:
    raise RuntimeError("flag store down")


async def test_when_no_provider_applies_an_init_clears_the_text_without_a_thread(
    register: _Register, monkeypatch: pytest.MonkeyPatch
) -> None:
    off = _ScopedProvider(lambda: "Never read.", lambda _conversation: False)
    register_session_instructions_provider(off)
    hops = _thread_hops(monkeypatch)
    payload = build_runner_session_init_payload(_conversation(), server_version="1.0")

    sent = await with_session_instructions(payload, _conversation())

    # The same "" and [] a provider with nothing sends, so the runner clears its copy.
    assert sent[SESSION_INIT_PAYLOAD_KEY] == {
        **payload[SESSION_INIT_PAYLOAD_KEY],  # type: ignore[dict-item]
        "session_instructions": "",
        "session_skills": [],
    }
    assert hops == [] and off.threads == [] and off.asked == ["conv_instr"]
    assert current_session_instructions(_conversation()) is None and off.threads == []


async def test_only_the_providers_that_apply_are_read_on_a_worker_thread(
    register: _Register, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    off = _ScopedProvider(lambda: "Never read.", lambda _conversation: False)
    on = _ScopedProvider(lambda: "Scoped.", lambda _conversation: True)
    unsure = _ScopedProvider(lambda: "Unsure.", _cant_tell)
    for provider in (off, on):
        register_session_instructions_provider(provider)
    plain = register(lambda: "Plain.")
    register_session_instructions_provider(unsure)
    hops = _thread_hops(monkeypatch)
    payload = build_runner_session_init_payload(_conversation(), server_version="1.0")

    sent = await with_session_instructions(payload, _conversation())

    envelope = sent[SESSION_INIT_PAYLOAD_KEY]
    assert isinstance(envelope, dict)
    # A provider without the check, or whose check fails, is read as before.
    assert envelope["session_instructions"] == "Scoped.\n\nPlain.\n\nUnsure."
    assert hops == [session_instructions._read_providers]
    assert off.threads == [] and len(on.threads + plain.threads + unsure.threads) == 3
    assert threading.get_ident() not in on.threads + plain.threads + unsure.threads
    assert "couldn't say whether it applies" in caplog.text


async def test_a_failed_read_by_a_provider_that_applies_still_keeps_the_runner_s_text(
    register: _Register, monkeypatch: pytest.MonkeyPatch
) -> None:
    register_session_instructions_provider(_ScopedProvider(lambda: "Off.", lambda _c: False))
    register_session_instructions_provider(_ScopedProvider(_raise, lambda _c: True))
    payload = build_runner_session_init_payload(_conversation(), server_version="1.0")

    assert await with_session_instructions(payload, _conversation()) is payload


@pytest.mark.parametrize(
    ("persistent", "cancel"),
    [(False, False), (True, False), (True, True)],
    ids=["recovers", "keeps-cached-text", "cancellation-stops-queries"],
)
async def test_transient_store_read_grid(register, monkeypatch, tmp_path, persistent, cancel):
    # Real SQLite lock failures must retry without replacing a complete cached mandate.
    import sqlite3

    from sqlalchemy import create_engine, event

    from omnigent.runner import session_instructions as runner_instructions

    path = tmp_path / "instructions.db"
    engine = create_engine(f"sqlite:///{path}", connect_args={"timeout": 0})
    with engine.begin() as connection:
        connection.exec_driver_sql("CREATE TABLE instructions (text TEXT)")
        connection.exec_driver_sql("INSERT INTO instructions VALUES ('Fresh instructions.')")
    locker = sqlite3.connect(path, check_same_thread=False)
    locker.execute("BEGIN EXCLUSIVE")
    state = SimpleNamespace(now=0.0, pauses=[])
    paused, cancelled = threading.Event(), threading.Event()
    query_after_cancel = asyncio.Event()
    loop = asyncio.get_running_loop()

    @event.listens_for(engine, "before_cursor_execute")
    def query_budget(*_args):
        if cancelled.is_set():
            loop.call_soon_threadsafe(query_after_cancel.set)

    def pause(seconds, stop):
        state.pauses.append(seconds)
        state.now += seconds
        if cancel:
            paused.set()
            assert stop.wait(10), "The init must signal cancellation to its worker"
            cancelled.set()
        elif not persistent:
            locker.rollback()

    def read():
        with engine.connect() as connection:
            return connection.exec_driver_sql("SELECT text FROM instructions").scalar_one()

    monkeypatch.setattr(session_instructions, "_clock", lambda: state.now, raising=False)
    monkeypatch.setattr(session_instructions, "_pause", pause, raising=False)
    monkeypatch.setattr(runner_instructions, "_latest", {"conv_instr": "Cached instructions."})
    monkeypatch.setattr(runner_instructions, "_latest_update", {})
    register(read)
    try:
        payload = build_runner_session_init_payload(_conversation(), server_version="1.0")
        slots = asyncio.Semaphore(1)
        if cancel:
            task = asyncio.create_task(
                with_session_instructions(payload, _conversation(), store_slots=slots)
            )
            assert await asyncio.to_thread(paused.wait, 5)
            assert slots.locked()
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert await asyncio.to_thread(cancelled.wait, 5)
            with pytest.raises(TimeoutError):
                await asyncio.wait_for(query_after_cancel.wait(), timeout=0.1)
            assert not slots.locked()
            assert (
                runner_instructions.latest_session_instructions("conv_instr")
                == "Cached instructions."
            )
            return
        result = await with_session_instructions(payload, _conversation(), store_slots=slots)
        envelope = parse_runner_session_init_envelope(result)
        assert envelope is not None
        runner_instructions.remember_session_instructions(
            "conv_instr", envelope.session_instructions
        )
        assert runner_instructions.latest_session_instructions("conv_instr") == (
            "Cached instructions." if persistent else "Fresh instructions."
        )
        assert state.pauses and state.now < 5
    finally:
        locker.rollback()
        locker.close()
        engine.dispose()


async def test_slow_uncached_read_keeps_its_slot_until_complete(register, monkeypatch):
    # A slow uncached launch must keep its mandate and store slot throughout the read.
    from omnigent.runner import session_instructions as runner_instructions

    entered, release = threading.Event(), threading.Event()

    def read():
        entered.set()
        assert release.wait(15), "The test must release the provider thread"
        return "Slow instructions."

    monkeypatch.setattr(runner_instructions, "_latest", {})
    monkeypatch.setattr(runner_instructions, "_latest_update", {})
    register(read)
    slots = asyncio.Semaphore(1)
    payload = build_runner_session_init_payload(_conversation(), server_version="1.0")
    task = asyncio.create_task(
        with_session_instructions(payload, _conversation(), store_slots=slots)
    )
    try:
        assert await asyncio.to_thread(entered.wait, 5)
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(asyncio.shield(task), timeout=5.1)
        assert slots.locked()
    finally:
        release.set()
    result = await task
    envelope = parse_runner_session_init_envelope(result)
    assert envelope is not None
    runner_instructions.remember_session_instructions("conv_instr", envelope.session_instructions)
    assert runner_instructions.latest_session_instructions("conv_instr") == "Slow instructions."
    assert not slots.locked()
