"""Guards prompt-channel updates from runner turn to persisted transcript echo."""

from typing import Any

import httpx
import pytest

from omnigent.runner import create_runner_app
from omnigent.runner import session_instructions as instructions
from omnigent.runner.native.orchestration import _native_startup_instructions
from omnigent.runner.resource_registry import SessionResourceRegistry
from omnigent.runner.session_instructions_refresh import refresh_only
from omnigent.runtime import pending_inputs
from omnigent.runtime import project_instructions_notice as notice
from omnigent.server.routes._sessions.orchestration import _persist_external_conversation_item
from omnigent.server.schemas import SessionEventInput
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.terminals import TerminalRegistry
from tests._helpers.native_bridge import isolate_native_bridge_roots
from tests.runner.conftest import _FakeProcessManager, _ScriptedHarnessClient, _sse
from tests.server.helpers import register_test_runner

IMAGE = {"type": "input_image", "image_url": "data:image/png;base64,eA=="}


def echo(text: str) -> SessionEventInput:
    return SessionEventInput(
        type="external_conversation_item",
        data={
            "item_type": "message",
            "item_data": {"role": "user", "content": [{"type": "input_text", "text": text}]},
        },
    )


@pytest.fixture
async def stack(app: Any, db_uri: str, tmp_path: Any, monkeypatch: Any) -> Any:
    isolate_native_bridge_roots(tmp_path / "bridges", monkeypatch)
    for state in ("_latest", "_given", "_pending", "_nonce_session"):
        monkeypatch.setattr(instructions, state, {})
    monkeypatch.setattr(instructions, "_prompt_channel", set())
    pending_inputs.reset_for_tests()
    register_test_runner(app, "runner", capabilities=[notice.CAP_PROJECT_INSTRUCTION_NOTICE])
    store = SqlAlchemyConversationStore(db_uri)
    conversation = store.create_conversation(agent_id="a" * 32, runner_id="runner")
    terminal = _ScriptedHarnessClient([])
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://server.example.com"
    ) as server:
        runner = create_runner_app(
            process_manager=_FakeProcessManager(terminal),
            server_client=server,
            resource_registry=SessionResourceRegistry(terminal_registry=TerminalRegistry()),
        )
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=refresh_only(runner)),
            base_url="http://runner.example.com",
        ) as client:
            yield client, conversation, terminal, store
    pending_inputs.reset_for_tests()


FACTORY = notice.FACTORY_PROJECT_NOTICE_HEADING + "\n"
KEY = notice.PROJECT_INSTRUCTION_NOTICE_TURN_KEY


async def run_turn(
    client: Any, terminal: Any, session_id: str, content: list[Any], *, stripping: bool = True
) -> Any:
    terminal._sse_frames = [
        _sse({"type": "response.created", "response": {"id": "response"}}),
        _sse(
            {"type": "response.completed", "response": {"id": "response", "status": "completed"}}
        ),
    ]
    body = {"type": "message", "role": "user", "harness": "codex-native", "content": content}
    body["harness_override"] = "codex-native"
    result = await client.post(
        f"/v1/sessions/{session_id}/events?stream=true",
        json={**body, **({KEY: True} if stripping else {})},
    )
    assert result.status_code == 200
    return terminal.posted_bodies[-1]["content"]


async def test_update_rides_the_next_text_turn_and_leaves_the_echo(stack: Any) -> None:
    client, conversation, terminal, store = stack
    session_id = conversation.id
    instructions.remember_session_instructions(session_id, FACTORY + "Old mandate.")
    launch = await _native_startup_instructions(None, None, session_id)
    nonce = notice.session_nonce(session_id)
    assert nonce in launch
    refreshed = await client.post(
        f"/v1/sessions/{session_id}/instructions",
        json={"session_instructions": FACTORY + "New mandate."},
    )
    assert refreshed.status_code == 200

    # Deferred past attachment and command turns, then delivered on the next text turn.
    for deferred in (
        [{"type": "input_text", "text": "Look."}, IMAGE],
        [{"type": "input_text", "text": "/help"}],
    ):
        assert await run_turn(client, terminal, session_id, deferred) == deferred
    assert instructions.session_instructions_update(session_id) is not None
    person = [{"type": "input_text", "text": "Ship it."}]
    forwarded = (await run_turn(client, terminal, session_id, person))[0]["text"]
    assert forwarded.startswith(
        notice.instructions_update_block(
            notice.compose_project_instructions_update(FACTORY + "New mandate."), nonce
        )
    )
    assert instructions.session_instructions_update(session_id) is None

    pending_id = pending_inputs.record(session_id, person, stable_id="b" * 32)
    pending_inputs.mark_delivery_stage(session_id, pending_id, "forward_requested")
    item_id = await _persist_external_conversation_item(
        session_id, conversation, echo(forwarded), store, enabled=False
    )
    assert store.get_item(session_id, item_id).data.content[0]["text"] == "Ship it."
    assert pending_inputs.pending_id_for_stable_id(session_id, "b" * 32) is None


@pytest.mark.parametrize(
    ("launched", "stripping"),
    [
        # An older server can't strip the block from its echo.
        pytest.param(FACTORY + "Old mandate.", False, id="old-server"),
        # Factory off at launch: a fork environment's text alone gets no nonce note.
        pytest.param("Fork environment.", True, id="factory-off-at-launch"),
    ],
)
async def test_no_block_unless_noted_and_stripped(
    stack: Any, launched: str, stripping: bool
) -> None:
    client, conversation, terminal, _ = stack
    session_id = conversation.id
    instructions.remember_session_instructions(session_id, launched)
    launch = await _native_startup_instructions(None, None, session_id)
    assert (notice.session_nonce(session_id) in launch) == launched.startswith(FACTORY)
    instructions.remember_session_instructions(session_id, FACTORY + "New mandate.")
    person = [{"type": "input_text", "text": "Quote <omnigent-project-instructions>."}]
    forwarded = await run_turn(client, terminal, session_id, person, stripping=stripping)
    assert forwarded == (
        notice.neutralize_person_text(person) if launched.startswith(FACTORY) else person
    )
    assert instructions.session_instructions_update(session_id) is not None


@pytest.mark.parametrize(
    ("capable", "stage", "echoed"),
    [
        (True, "forward_requested", "notice"),
        (False, "forward_requested", "notice"),
        (True, "server_queued", "notice"),
        (True, "forward_requested", "neutralized"),
    ],
)
async def test_echo_settles_only_its_dispatched_input(
    stack: Any, app: Any, capable: bool, stage: str, echoed: str
) -> None:
    _, conversation, _, store = stack
    session_id = conversation.id
    if not capable:
        app.state.tunnel_registry.get("runner").hello.capabilities = []
    older = pending_inputs.record(
        session_id, [{"type": "input_text", "text": "Older."}], stable_id="c" * 32
    )
    person = "Quote: <Omnigent-Project-Instructions>Example.</Omnigent-Project-Instructions>"
    neutral = notice.normalize_person_text(person)
    text = (
        notice.instructions_update_block("New mandate.", "d" * 32) + "\n\n" + neutral
        if echoed == "notice"
        else neutral
    )
    pending_id = pending_inputs.record(
        session_id, [{"type": "input_text", "text": person}], stable_id="b" * 32
    )
    if stage != "server_queued":
        pending_inputs.mark_delivery_stage(session_id, pending_id, stage)
    item_id = await _persist_external_conversation_item(
        session_id, conversation, echo(text), store, enabled=False
    )
    settled = capable and stage == "forward_requested"
    assert store.get_item(session_id, item_id).data.content[0]["text"] == (
        neutral if settled else text
    )
    assert pending_inputs.pending_id_for_stable_id(session_id, "b" * 32) == (
        None if settled else pending_id
    )
    if capable:
        assert pending_inputs.pending_id_for_stable_id(session_id, "c" * 32) == older
