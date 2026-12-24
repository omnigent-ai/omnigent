"""An MCP server gets the answer the person gave, not one the schema implies.

``elicitation/create`` is how an MCP server asks for something it cannot
decide alone — "which environment?", "what should I name the branch?". The
server declares the shape in ``requestedSchema`` and expects that shape back
in ``ElicitResult.content``.

The web UI already collects those answers: a schema with an ``answer`` enum
renders option buttons that post ``{"answer": "<label>"}``. What the runner
did with them is what these tests pin — the verdict registry carried a bare
bool, so the answer was dropped on arrival and the accept was filled in from
the schema instead. A person choosing "prod" from three options had "dev"
sent on their behalf, because auto-fill takes the first enum value.
"""

from __future__ import annotations

import asyncio
import copy
import json
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import ANY

import httpx
import pytest
from mcp.types import ElicitRequestFormParams, ErrorData

from omnigent.planes.routes import iter_effective_routes
from omnigent.runner import pending_approvals
from omnigent.runner.mcp_manager import RunnerMcpManager
from omnigent.tools._elicitation_schema import build_accept_content_from_schema
from omnigent.util import http_retry

ELICIT_ID = "elicit_env_choice"
SESSION = "conv_mcp_elicit"

#: What an MCP server asking a real question sends.
ENV_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {"answer": {"type": "string", "enum": ["dev", "staging", "prod"]}},
}


@pytest.fixture(autouse=True)
def _clean_registry() -> object:
    """The verdict registry is process-global; keep this module's ids out."""
    pending_approvals.reset_for_tests()
    yield
    pending_approvals.reset_for_tests()


async def _park_then(
    resolve: Any,
) -> pending_approvals.Verdict:
    """Park on a verdict and deliver *resolve* once the Future is registered."""

    async def _deliver() -> None:
        for _ in range(200):
            if ELICIT_ID in pending_approvals._pending:
                break
            await asyncio.sleep(0.001)
        resolve()

    waiter = asyncio.ensure_future(
        pending_approvals.wait_for_user_verdict(
            elicitation_id=ELICIT_ID,
            conversation_id=SESSION,
            publish_event=lambda _s, _e: None,
            timeout_seconds=5.0,
        )
    )
    await _deliver()
    return await waiter


async def test_the_chosen_option_reaches_the_waiting_caller() -> None:
    """The whole point: "prod" was chosen, so "prod" is what comes back.

    Without this the caller only learned that *someone* accepted, and had to
    invent the field the server asked for.
    """
    verdict = await _park_then(
        lambda: pending_approvals.resolve(ELICIT_ID, True, {"answer": "prod"})
    )

    assert verdict.approved is True
    assert verdict.content == {"answer": "prod"}


async def test_auto_fill_would_have_sent_a_different_answer() -> None:
    """Names the damage, so a revert reads as a behaviour change.

    The schema fallback picks the first enum value. That is a reasonable
    guess for a surface that collected nothing, and the wrong answer whenever
    a person actually chose.
    """
    auto_filled = build_accept_content_from_schema(ENV_SCHEMA)

    assert auto_filled == {"answer": "dev"}

    verdict = await _park_then(
        lambda: pending_approvals.resolve(ELICIT_ID, True, {"answer": "prod"})
    )

    assert verdict.content != auto_filled


async def test_a_bare_approval_carries_no_content() -> None:
    """A yes/no card collects no fields, and must not invent any.

    ``None`` is the signal that lets the MCP caller fall back to the schema
    auto-fill rather than sending an empty map the server's schema rejects.
    """
    verdict = await _park_then(lambda: pending_approvals.resolve(ELICIT_ID, True))

    assert verdict.approved is True
    assert verdict.content is None


async def test_a_decline_is_a_decline_whatever_was_typed() -> None:
    """The registry reports the verdict faithfully; refusal is the caller's job.

    ``_elicit`` returns a bare ``ElicitResult(action="decline")`` on a false
    verdict, so anything typed before the refusal never reaches the server —
    pinned end-to-end in ``test_a_declined_elicitation_sends_no_content``.
    """
    verdict = await _park_then(
        lambda: pending_approvals.resolve(ELICIT_ID, False, {"answer": "prod"})
    )

    assert verdict.approved is False


async def test_a_timeout_is_a_decline_with_no_content() -> None:
    """Nobody answered, so there is no answer to carry."""
    verdict = await pending_approvals.wait_for_user_verdict(
        elicitation_id=ELICIT_ID,
        conversation_id=SESSION,
        publish_event=lambda _s, _e: None,
        timeout_seconds=0.01,
    )

    assert verdict.approved is False
    assert verdict.content is None
    assert verdict.timed_out is True


async def test_multi_field_and_free_form_answers_survive() -> None:
    """MCP allows several properties, and values the schema cannot guess.

    ``build_accept_content_from_schema`` gives up on exactly these (it
    returns ``None`` for a free-form string), which is why the person's own
    answer has to be the thing that travels.
    """
    typed: dict[str, Any] = {"branch": "release/2.4", "notify": True, "reviewers": ["ana", "kai"]}

    verdict = await _park_then(lambda: pending_approvals.resolve(ELICIT_ID, True, typed))

    free_form = {"type": "object", "properties": {"branch": {"type": "string"}}}

    assert verdict.content == typed
    assert build_accept_content_from_schema(free_form) is None


class _StubServerClient:
    """Enough of ``httpx.AsyncClient`` for the elicitation callback's POST."""

    async def post(self, url: str, json: Any = None, timeout: float = 30.0) -> Any:
        class _Resp:
            status_code = 200

            @staticmethod
            def raise_for_status() -> None:
                return None

            @staticmethod
            def json() -> dict[str, str]:
                return {"elicitation_id": ELICIT_ID}

        return _Resp()


async def _elicit_with(resolve: Any) -> Any:
    """Drive the real inline-elicitation callback, delivering *resolve* mid-park."""
    manager = RunnerMcpManager(server_client=cast(Any, _StubServerClient()))
    callback = manager._build_elicitation_callback()
    params = ElicitRequestFormParams(
        message="Which environment?", requestedSchema=cast(Any, ENV_SCHEMA)
    )

    task = asyncio.ensure_future(callback(SESSION, params))
    for _ in range(500):
        if ELICIT_ID in pending_approvals._pending:
            break
        await asyncio.sleep(0.001)
    resolve()
    return await task


async def test_the_server_receives_the_option_the_person_picked() -> None:
    """End to end through the real callback: "prod" chosen, "prod" sent.

    This is the behaviour the fix exists for. Before it, the callback
    discarded the verdict's content and auto-filled ``{"answer": "dev"}``
    from the schema — the first enum value — so the server acted on an
    environment nobody selected.
    """
    result = await _elicit_with(
        lambda: pending_approvals.resolve(ELICIT_ID, True, {"answer": "prod"})
    )

    assert result.action == "accept"
    assert result.content == {"answer": "prod"}


@pytest.mark.parametrize("persistent", [False, True])
async def test_a_rate_limited_question_waits_out_the_limit(persistent, monkeypatch) -> None:
    """A 429 means the server didn't take the question: wait it out, never auto-decline."""
    clock = {"now": 0.0}
    pauses: list[float] = []

    async def pause(seconds: float) -> None:
        pauses.append(seconds)
        clock["now"] += seconds

    monkeypatch.setattr(http_retry, "_clock", lambda: clock["now"])
    monkeypatch.setattr(http_retry, "_sleep", pause)
    posts: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        posts.append(request)
        if persistent or len(posts) == 1:
            return httpx.Response(429, headers={"Retry-After": "2"})
        return httpx.Response(200, json={"elicitation_id": ELICIT_ID})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(respond), base_url="http://server"
    ) as client:
        manager = RunnerMcpManager(server_client=client)
        callback = manager._build_elicitation_callback()
        params = ElicitRequestFormParams(
            message="Which environment?", requestedSchema=cast(Any, ENV_SCHEMA)
        )
        task = asyncio.ensure_future(callback(SESSION, params))
        if not persistent:
            for _ in range(500):
                if ELICIT_ID in pending_approvals._pending:
                    break
                await asyncio.sleep(0.001)
            pending_approvals.resolve(ELICIT_ID, True, {"answer": "prod"})
        result = await task

    assert pauses and pauses[0] >= 2
    if persistent:
        assert isinstance(result, ErrorData)
        assert "rate limited" in result.message
        assert ELICIT_ID not in pending_approvals._pending
        assert clock["now"] <= 60
    else:
        assert len(posts) == 2
        assert result.action == "accept"
        assert result.content == {"answer": "prod"}


@pytest.mark.parametrize("failure", ["server_error", "dropped_connection", "no_elicitation_id"])
async def test_a_question_that_cannot_reach_the_user_is_an_error_not_a_decline(failure) -> None:
    """Nobody was asked, so the MCP server must not hear the user's "no"."""
    posts: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        posts.append(request)
        if failure == "server_error":
            return httpx.Response(500, json={"error": {"code": "internal_error"}})
        if failure == "dropped_connection":
            raise httpx.ConnectError("connection reset", request=request)
        return httpx.Response(200, json={})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(respond), base_url="http://server"
    ) as client:
        manager = RunnerMcpManager(server_client=client)
        callback = manager._build_elicitation_callback()
        params = ElicitRequestFormParams(
            message="Which environment?", requestedSchema=cast(Any, ENV_SCHEMA)
        )
        result = await callback(SESSION, params)

    assert len(posts) == 1
    assert isinstance(result, ErrorData)
    assert "Couldn't reach the user" in result.message
    assert not pending_approvals._pending


async def test_reconnect_republishes_the_same_question_with_a_fresh_id() -> None:
    """A restart recreates presentation state without replaying the MCP tool."""

    class _ReconnectServerClient:
        def __init__(self) -> None:
            self.bodies: list[dict[str, Any]] = []

        async def post(self, url: str, json: Any = None, timeout: float = 30.0) -> Any:
            del url, timeout
            self.bodies.append(copy.deepcopy(json))
            elicitation_id = f"elicit_generation_{len(self.bodies)}"

            class _Resp:
                status_code = 200

                @staticmethod
                def raise_for_status() -> None:
                    return None

                @staticmethod
                def json() -> dict[str, str]:
                    return {"elicitation_id": elicitation_id}

            return _Resp()

    server_client = _ReconnectServerClient()
    manager = RunnerMcpManager(server_client=cast(Any, server_client))
    callback = manager._build_elicitation_callback()
    params = ElicitRequestFormParams(
        message="Which environment?", requestedSchema=cast(Any, ENV_SCHEMA)
    )
    task = asyncio.create_task(callback(SESSION, params))
    try:
        for _ in range(1000):
            if "elicit_generation_1" in pending_approvals._pending:
                break
            await asyncio.sleep(0.001)
        assert pending_approvals.notify_server_reconnect() == 1
        for _ in range(1000):
            if "elicit_generation_2" in pending_approvals._pending:
                break
            await asyncio.sleep(0.001)
        assert pending_approvals.resolve("elicit_generation_2", True, {"answer": "prod"})

        result = await task
    finally:
        if not task.done():
            task.cancel()

    assert result.action == "accept"
    assert result.content == {"answer": "prod"}
    assert server_client.bodies == [
        {
            "type": "mcp_elicitation",
            "data": {"message": "Which environment?", "requestedSchema": ENV_SCHEMA},
        },
        {
            "type": "mcp_elicitation",
            "data": {"message": "Which environment?", "requestedSchema": ENV_SCHEMA},
        },
    ]


async def test_a_bare_approval_still_falls_back_to_the_schema() -> None:
    """A yes/no surface collects nothing, so the guess is better than nothing.

    Keeps the REPL and the binary approve card working: the server asked for
    a field and must get one, even when the surface had no way to ask.
    """
    result = await _elicit_with(lambda: pending_approvals.resolve(ELICIT_ID, True))

    assert result.action == "accept"
    assert result.content == build_accept_content_from_schema(ENV_SCHEMA)


async def test_a_declined_elicitation_sends_no_content() -> None:
    """Refusal is refusal — nothing typed beforehand travels with it."""
    result = await _elicit_with(
        lambda: pending_approvals.resolve(ELICIT_ID, False, {"answer": "prod"})
    )

    assert result.action == "decline"
    assert result.content is None


@pytest.mark.parametrize(
    "runner_owned, elicitation_id",
    [
        (True, ELICIT_ID),
        (False, "elicit_claude_" + "a" * 32),
        (False, "elicit_codex_" + "a" * 32),
        (False, "elicit_eval_" + "a" * 32),
        (False, "elicit_pi_" + "a" * 32),
        (False, "elicit_claude_mcp_" + "a" * 32),
        (True, "elicit_claude_mcp_" + "a" * 32),
        (False, "elicit_codex_hooks_session_" + "a" * 16),
        (True, "elicit_codex_hooks_session_" + "a" * 16),
    ],
)
@pytest.mark.parametrize("action", ["accept", "decline", "cancel"])
async def test_runner_approval_content_and_decline_interrupt_ownership(
    runner_owned: bool, elicitation_id: str, action: str
) -> None:
    """The regression boundary, exercised through the real HTTP handler.

    Every other test here calls ``resolve`` directly, which is precisely the
    line the old handler never reached with content. Posting the approval the
    way the Omnigent server posts it is what proves the handler forwards it.
    """
    import httpx

    from omnigent.runner import create_runner_app
    from tests.runner.conftest import _FakeProcessManager, _ScriptedHarnessClient
    from tests.runner.helpers import NullServerClient

    harness_client = _ScriptedHarnessClient([])
    app = create_runner_app(
        process_manager=cast(Any, _FakeProcessManager(harness_client)),
        server_client=cast(Any, NullServerClient()),
    )
    parked = pending_approvals.register(elicitation_id) if runner_owned else None
    try:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://runner") as client:
            resp = await client.post(
                f"/v1/sessions/{SESSION}/events",
                json={
                    "type": "approval",
                    "data": {
                        "elicitation_id": elicitation_id,
                        "action": action,
                        "content": {"answer": "prod"},
                    },
                },
            )
            assert resp.status_code in (200, 204)
        if parked is not None:
            assert parked.done(), "the approval event never reached the registry"
            assert parked.result() == pending_approvals.Verdict(
                approved=action == "accept",
                content={"answer": "prod"} if action == "accept" else None,
            )
        assert [body["type"] for body in harness_client.patched_events] == (
            ["interrupt", "approval"]
            if action == "decline"
            and (
                runner_owned
                or not elicitation_id.startswith(
                    ("elicit_pi_", "elicit_claude_mcp_", "elicit_codex_hooks_")
                )
            )
            else ["approval"]
        )
        assert harness_client.patched_events[-1]["content"] == {"answer": "prod"}
    finally:
        pending_approvals.cleanup(elicitation_id)


@pytest.mark.parametrize("sdk_permission", [False, True])
async def test_reconnecting_session_stream_replays_only_unanswered_forms(
    sdk_permission: bool,
) -> None:
    from omnigent.runner import create_runner_app
    from omnigent.runtime import pending_elicitations
    from tests.runner.conftest import _FakeProcessManager, _ScriptedHarnessClient, _sse
    from tests.runner.helpers import NullServerClient

    requested, resolve, resolved, finish = (asyncio.Event() for _ in range(4))
    prompt = {
        "type": "response.elicitation_request",
        "elicitation_id": "elicit_claude_mcp_reconnect",
        "params": {"mode": "form", "message": "Choose", "requestedSchema": ENV_SCHEMA},
    }
    if sdk_permission:
        prompt["elicitation_id"] = "elicit_permission_reconnect"
        prompt["params"]["policy_name"] = "claude_sdk_permission"

    # Hold the harness boundary while the real runner's server subscriber changes.
    class HeldHarness(_ScriptedHarnessClient):
        @asynccontextmanager
        async def stream(self, *_args: Any, **_kwargs: Any) -> Any:
            async def frames() -> Any:
                yield _sse({"type": "response.created", "response": {"id": "resp_form"}})
                yield _sse(prompt)
                requested.set()
                await resolve.wait()
                yield _sse(
                    {
                        "type": "response.elicitation_resolved",
                        "elicitation_id": prompt["elicitation_id"],
                    }
                )
                resolved.set()
                await finish.wait()
                yield _sse(
                    {
                        "type": "response.completed",
                        "response": {"id": "resp_form", "status": "completed"},
                    }
                )

            yield SimpleNamespace(status_code=200, aiter_text=frames)

    app = create_runner_app(
        process_manager=cast(Any, _FakeProcessManager(HeldHarness([]))),
        server_client=cast(Any, NullServerClient()),
    )
    endpoint = next(
        route.endpoint
        for route in iter_effective_routes(app.routes)
        if route.path == "/v1/sessions/{session_id}/stream"
    )
    pending_elicitations.reset_for_tests()
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://runner") as client:
        turn = asyncio.create_task(
            client.post(
                f"/v1/sessions/{SESSION}/events?stream=true",
                json={"type": "message", "role": "user", "model": "fixture", "content": "Ask"},
            )
        )
        try:
            async with asyncio.timeout(5):
                await requested.wait()
                queue = app.state.session_event_queues[SESSION]
                delivered = []
                while not queue.empty():
                    delivered.append(queue.get_nowait())
                assert {**prompt, "turn_id": "resp_form"} in delivered
                # The original server consumed the prompt, then lost its in-memory index.
                reconnected = (await endpoint(SESSION)).body_iterator
                await anext(reconnected)
                frame = await anext(reconnected)
                assert json.loads(frame.decode().removeprefix("data: ")) == {
                    **prompt,
                    "turn_id": "resp_form",
                    "stream_epoch": ANY,
                    "stream_seq": ANY,
                }
                await reconnected.aclose()
                resolve.set()
                await resolved.wait()
                while not queue.empty():
                    queue.get_nowait()
                app.state.drain_session_streams()
                after_answer = (await endpoint(SESSION)).body_iterator
                await anext(after_answer)
                assert await anext(after_answer) == b"data: [DONE]\n\n"
                await after_answer.aclose()
        finally:
            resolve.set()
            finish.set()
            await asyncio.wait_for(turn, timeout=5)
            pending_elicitations.reset_for_tests()


@pytest.mark.parametrize("successor", [False, True])
@pytest.mark.parametrize("prompt_kind", ["mcp", "permission", "question"])
async def test_dead_sdk_harness_drops_only_its_own_pending_forms(
    successor: bool, prompt_kind: str
) -> None:
    from omnigent.runner import create_runner_app
    from omnigent.runtime import pending_elicitations
    from tests.runner.conftest import _FakeProcessManager, _ScriptedHarnessClient, _sse
    from tests.runner.helpers import NullServerClient

    def prompt(elicitation_id: str) -> dict[str, Any]:
        return {
            "type": "response.elicitation_request",
            "elicitation_id": elicitation_id,
            "params": {"mode": "form", "message": "Choose", "requestedSchema": ENV_SCHEMA},
        }

    dead = prompt("elicit_claude_mcp_dead" if prompt_kind == "mcp" else "elicit_dead")
    if prompt_kind != "mcp":
        dead["params"]["policy_name"] = "claude_sdk_permission"
    if prompt_kind == "question":
        dead["params"]["phase"] = "pre_tool_use"
        dead["params"]["ask_user_question"] = {"questions": [{"question": "Choose"}]}
    runner_owned = prompt("elicit_runner_approval")
    independent = prompt("elicit_native_background")
    independent["params"]["native_delivery"] = True
    next_turn = prompt("elicit_claude_mcp_successor")

    class DeadHarness(_ScriptedHarnessClient):
        @asynccontextmanager
        async def stream(self, *_args: Any, **_kwargs: Any) -> Any:
            async def frames() -> Any:
                yield _sse({"type": "response.created", "response": {"id": "resp_dead"}})
                yield _sse(dead)
                yield _sse(independent)
                pending_elicitations.record_publish(SESSION, runner_owned)
                if successor:
                    app.state.begin_turn_slot(SESSION)
                    app.state.live_response_id[SESSION] = "resp_successor"
                    pending_elicitations.record_publish(SESSION, next_turn)
                # A killed process cannot emit its scaffold's finally/resolve event.
                raise httpx.ReadError("harness process exited")

            yield SimpleNamespace(status_code=200, aiter_text=frames)

    app = create_runner_app(
        process_manager=cast(Any, _FakeProcessManager(DeadHarness([]))),
        server_client=cast(Any, NullServerClient()),
    )
    pending_elicitations.reset_for_tests()
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://runner"
        ) as client:
            response = await client.post(
                f"/v1/sessions/{SESSION}/events?stream=true",
                json={"type": "message", "role": "user", "model": "fixture", "content": "Ask"},
            )
        assert ("response.failed" in response.text) is not successor
        if successor:
            assert app.state.live_response_id[SESSION] == "resp_successor"
        independent_published = {**independent, "turn_id": "resp_dead"}
        expected = (
            [independent_published, runner_owned, next_turn]
            if successor
            else [independent_published, runner_owned]
        )
        assert pending_elicitations.snapshot_for(SESSION) == expected
        queue = app.state.session_event_queues[SESSION]
        events = []
        while not queue.empty():
            events.append(queue.get_nowait())
        assert {
            "type": "response.elicitation_resolved",
            "elicitation_id": dead["elicitation_id"],
            "reason": "unanswered",
            "turn_id": "resp_dead",
        } in events
        # A fresh server must receive only prompts whose awaiters survived.
        app.state.drain_session_streams()
        endpoint = next(
            route.endpoint
            for route in iter_effective_routes(app.routes)
            if route.path == "/v1/sessions/{session_id}/stream"
        )
        stream = (await endpoint(SESSION)).body_iterator
        await anext(stream)
        for position, pending in enumerate(expected, start=1):
            frame = await anext(stream)
            assert json.loads(frame.decode().removeprefix("data: ")) == {
                **pending,
                "stream_epoch": ANY,
                "stream_seq": position,
            }
        assert await anext(stream) == b"data: [DONE]\n\n"
        await stream.aclose()
    finally:
        pending_elicitations.reset_for_tests()


async def _elicit_with_schema(schema: dict[str, Any], resolve: Any) -> Any:
    """Drive the real inline callback against *schema*, resolving mid-park."""
    manager = RunnerMcpManager(server_client=cast(Any, _StubServerClient()))
    callback = manager._build_elicitation_callback()
    params = ElicitRequestFormParams(
        message="Name the release branch", requestedSchema=cast(Any, schema)
    )

    task = asyncio.ensure_future(callback(SESSION, params))
    for _ in range(500):
        if ELICIT_ID in pending_approvals._pending:
            break
        await asyncio.sleep(0.001)
    resolve()
    return await task


async def test_an_unanswerable_schema_declines_rather_than_inventing() -> None:
    """A required free-form field nobody filled in must not become an accept.

    ``build_accept_content_from_schema`` cannot guess a string, so the old
    fallback produced ``accept`` with no content at all — an answer that
    violates the very schema the server published. Declining is the outcome
    the server already has a path for.
    """
    result = await _elicit_with_schema(
        {
            "type": "object",
            "properties": {"branch": {"type": "string"}},
            "required": ["branch"],
        },
        lambda: pending_approvals.resolve(ELICIT_ID, True),
    )

    assert result.action == "decline"


async def test_optional_fields_still_accept_without_an_answer() -> None:
    """A schema whose fields are all optional legally accepts no content.

    Only a ``required`` list makes an empty accept malformed — converting an
    optional-field consent into a decline would invert the person's answer.
    """
    result = await _elicit_with_schema(
        {"type": "object", "properties": {"note": {"type": "string"}}},
        lambda: pending_approvals.resolve(ELICIT_ID, True),
    )

    assert result.action == "accept"


async def test_an_answer_outside_the_enum_declines_rather_than_substituting() -> None:
    """Content arrives from a browser, so it is checked, not trusted.

    A value the schema never offered must not reach the server — and
    substituting a schema guess would repeat the original bug (the server
    acting on a value nobody chose), so the accept fails closed instead.
    """
    result = await _elicit_with(
        lambda: pending_approvals.resolve(ELICIT_ID, True, {"answer": "production"})
    )

    assert result.action == "decline"


async def test_a_wrongly_typed_answer_declines_rather_than_substituting() -> None:
    """A numeric answer to a string field fails closed, not into a guess."""
    result = await _elicit_with(lambda: pending_approvals.resolve(ELICIT_ID, True, {"answer": 1}))

    assert result.action == "decline"


# ── Proxy (MRTR) path ────────────────────────────────────────────────────────


def _mrtr_request(schema: dict[str, Any] | None) -> dict[str, Any]:
    """Build an ``inputRequests`` entry like the Omnigent server sends."""
    params: dict[str, Any] = {"message": "Which environment?", "mode": "form"}
    if schema is not None:
        params["requestedSchema"] = schema
    return {"method": "elicitation/create", "params": params}


def test_proxy_input_response_carries_the_conforming_answer() -> None:
    """The MRTR retry forwards the person's answer when it fits the schema."""
    from omnigent.runner.proxy_mcp_manager import _input_response

    verdict = pending_approvals.Verdict(approved=True, content={"answer": "prod"})

    entry = _input_response(verdict, _mrtr_request(ENV_SCHEMA))

    assert entry == {"action": "accept", "content": {"answer": "prod"}}


def test_proxy_input_response_declines_a_nonconforming_answer() -> None:
    """Browser content that fails schema validation never crosses the wire."""
    from omnigent.runner.proxy_mcp_manager import _input_response

    verdict = pending_approvals.Verdict(
        approved=True, content={"answer": "prod", "extra": "smuggled"}
    )

    entry = _input_response(verdict, _mrtr_request(ENV_SCHEMA))

    assert entry == {"action": "decline"}


def test_proxy_input_response_bare_accept_and_decline() -> None:
    """No content means a bare accept; a refusal is a decline either way."""
    from omnigent.runner.proxy_mcp_manager import _input_response

    accept = _input_response(pending_approvals.Verdict(approved=True), _mrtr_request(ENV_SCHEMA))
    decline = _input_response(pending_approvals.Verdict(approved=False), _mrtr_request(ENV_SCHEMA))

    assert accept == {"action": "accept"}
    assert decline == {"action": "decline"}


def test_proxy_bare_accept_auto_fills_a_consent_shaped_required_schema() -> None:
    """A content-less approve against a fillable required schema still accepts.

    Mirrors the inline path's fallback order: the surface collected nothing
    (a bare approve card, the REPL's y/n prompt), so a schema the auto-fill
    can answer — like the policy-ASK ``{"approved": boolean}`` — is filled
    rather than declined. Declining here inverted the person's yes.
    """
    from omnigent.runner.proxy_mcp_manager import _input_response

    policy_ask_schema: dict[str, Any] = {
        "type": "object",
        "properties": {"approved": {"type": "boolean"}},
        "required": ["approved"],
    }

    entry = _input_response(
        pending_approvals.Verdict(approved=True), _mrtr_request(policy_ask_schema)
    )

    assert entry == {"action": "accept", "content": {"approved": True}}


def test_proxy_bare_accept_declines_when_required_fields_cannot_be_filled() -> None:
    """A content-less approve against an unanswerable required schema declines.

    Mirrors the inline path's required-aware gate: the auto-fill cannot guess
    a free-form string, and forwarding ``{"action": "accept"}`` with no
    content for a schema whose fields are ``required`` is malformed — the
    server rejects it and the MRTR retry loop spins ("Approval loop
    exceeded") — so the proxy declines instead of sending a body the
    server's own schema will refuse.
    """
    from omnigent.runner.proxy_mcp_manager import _input_response

    required_schema: dict[str, Any] = {
        "type": "object",
        "properties": {"branch": {"type": "string"}},
        "required": ["branch"],
    }

    entry = _input_response(
        pending_approvals.Verdict(approved=True), _mrtr_request(required_schema)
    )

    assert entry == {"action": "decline"}


# ── Validator tightening (browser→server trust boundary) ────────────────────


def _validate(content: dict[str, Any], prop: dict[str, Any]) -> dict[str, Any] | None:
    """Validate one-field content against a one-property schema."""
    from omnigent.tools._elicitation_schema import validate_content_against_schema

    schema = {"type": "object", "properties": {"field": prop}}
    return validate_content_against_schema(cast(Any, {"field": content["field"]}), schema)


def test_a_nullable_union_field_rejects_the_wrong_type() -> None:
    """``anyOf: [string, null]`` (a ``str | None`` field) is not a free pass.

    A union declares its types per branch; an integer satisfies neither, so
    the answer must fail closed rather than skate past a missing top-level
    ``type``.
    """
    nullable_str = {"anyOf": [{"type": "string"}, {"type": "null"}]}

    assert _validate({"field": 123}, nullable_str) is None
    assert _validate({"field": "note"}, nullable_str) == {"field": "note"}
    assert _validate({"field": None}, nullable_str) == {"field": None}


def test_numeric_and_length_bounds_are_enforced() -> None:
    """``maximum`` / ``minLength`` are part of what the server asked for."""
    assert _validate({"field": 999}, {"type": "integer", "maximum": 100}) is None
    assert _validate({"field": 42}, {"type": "integer", "maximum": 100}) == {"field": 42}
    assert _validate({"field": "ab"}, {"type": "string", "minLength": 5}) is None
    assert _validate({"field": "abcde"}, {"type": "string", "minLength": 5}) == {"field": "abcde"}


def test_a_property_level_const_is_enforced() -> None:
    """A bare ``const`` pins the only acceptable answer."""
    assert _validate({"field": "dev"}, {"type": "string", "const": "prod"}) is None
    assert _validate({"field": "prod"}, {"type": "string", "const": "prod"}) == {"field": "prod"}


def test_array_items_enum_and_bounds_are_enforced() -> None:
    """A list answer may not smuggle members the array's ``items`` exclude."""
    prop: dict[str, Any] = {
        "type": "array",
        "items": {"type": "string", "enum": ["dev", "prod"]},
        "maxItems": 2,
    }

    assert _validate({"field": ["prod", "smuggled"]}, prop) is None
    assert _validate({"field": ["dev", "prod", "dev"]}, prop) is None
    assert _validate({"field": ["prod"]}, prop) == {"field": ["prod"]}


@pytest.mark.parametrize("runner_owned", [False, True], ids=["native-permission", "relay-policy"])
async def test_antigravity_decline_does_not_interrupt(
    runner_owned: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Both native permission and relay policy declines leave agy's turn running."""
    from unittest.mock import AsyncMock

    from tests.runner.conftest import _build_app_for_spec, _runner_client
    from tests.runner.native_helpers import _harness_spec

    monkeypatch.setattr(
        "omnigent.runner.app._launch_native_terminal", AsyncMock(return_value=True)
    )
    app, manager = await _build_app_for_spec(_harness_spec("antigravity-native"))
    elicitation_id = ELICIT_ID if runner_owned else "elicit_agy_" + "a" * 32
    parked = pending_approvals.register(elicitation_id) if runner_owned else None
    try:
        async with _runner_client(app) as client:
            created = await client.post(
                "/v1/sessions", json={"session_id": SESSION, "agent_id": "agent"}
            )
            assert created.status_code == 201, created.text
            response = await client.post(
                f"/v1/sessions/{SESSION}/events",
                json={
                    "type": "approval",
                    "data": {"elicitation_id": elicitation_id, "action": "decline"},
                },
            )
            assert response.status_code in (200, 204), response.text
        if parked is not None:
            assert parked.done() and not parked.result().approved
        assert [event["type"] for event in manager._client.patched_events] == ["approval"]
    finally:
        pending_approvals.cleanup(elicitation_id)
