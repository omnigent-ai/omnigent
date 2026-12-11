"""
The MCP proxy relays a runner's ``tools/call`` result string without parsing it,
only when no TOOL_RESULT policy could see the result.

``_handle_mcp_tools_call`` used to parse the runner's reply and render the JSON-RPC
envelope again: two full passes over every result, on the event loop. When no
TOOL_RESULT policy of the session could see the result and content capture is
off, it now splices the runner's serialized ``output`` string into the envelope.
The TOOL_RESULT phase still runs (fresh engine, under the session's policy lock),
without the result. Anything else parses as before.
"""

from __future__ import annotations

import json
import random
from collections.abc import Callable
from typing import Any

import httpx
import pytest
from starlette.responses import JSONResponse

from omnigent.policies.function import FunctionPolicy, resolve_function_policy
from omnigent.policies.types import EvaluationContext, PolicyResult
from omnigent.runtime import telemetry
from omnigent.runtime.policies.builder import (
    _ASK_ON_ADD_POLICY_SPEC,
    _ASK_ON_SCHEDULED_TASK_CHANGE_SPEC,
)
from omnigent.runtime.policies.engine import PolicyEngine
from omnigent.server.routes import sessions as sessions_mod
from omnigent.server.routes._sessions import orchestration
from omnigent.server.routes._sessions.orchestration import (
    _UNREAD_TOOL_RESULT,
    _mcp_ok_text_json_response,
    _runner_mcp_output_json,
)
from omnigent.server.routes.sessions import _handle_mcp_tools_call
from omnigent.spec.types import FunctionPolicySpec, Phase, PhaseSelector
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore

_SESSION_ID = "5f1d0c2b9e8a47d6b3c2a1f0e9d8c7b6"
_TOOL = "big__emit"
_ARGUMENTS = {"n": 32, "kind": "text"}


class _RecordingEngine(PolicyEngine):
    """A real engine that records every context it evaluates."""

    seen: list[EvaluationContext]

    async def evaluate(self, ctx: EvaluationContext, *, read_only: bool = False) -> PolicyResult:
        self.seen.append(ctx)
        return await super().evaluate(ctx, read_only=read_only)


def _upper_results(event: dict[str, Any]) -> dict[str, object]:
    """A TOOL_RESULT policy that rewrites the result, so a test can see it ran on it."""
    if event.get("type") != "tool_result":
        return {"result": "ALLOW"}
    return {"result": "ALLOW", "data": str(event["data"]["result"]).upper()}


def _result_policy(on: list[PhaseSelector] | None) -> FunctionPolicy:
    return FunctionPolicy(FunctionPolicySpec(name="upper_results", on=on), _upper_results)


@pytest.fixture()
def store(db_uri: str) -> SqlAlchemyConversationStore:
    store = SqlAlchemyConversationStore(db_uri)
    store.create_conversation(
        conversation_id=_SESSION_ID, agent_id="a6b5c4d3e2f14a0b9c8d7e6f5a4b3c2d"
    )
    return store


def _engine(store: SqlAlchemyConversationStore, policies: list[Any]) -> _RecordingEngine:
    engine = _RecordingEngine(
        policies=policies,
        label_defs={},
        ask_timeout=30,
        conversation_id=_SESSION_ID,
        initial_labels={},
        conversation_store=store,
    )
    engine.seen = []
    return engine


def _guards() -> list[FunctionPolicy]:
    """The approval guards every engine carries, as the builder appends them."""
    return [
        resolve_function_policy(_ASK_ON_ADD_POLICY_SPEC),
        resolve_function_policy(_ASK_ON_SCHEDULED_TASK_CHANGE_SPEC),
    ]


class _Harness:
    """Runs ``_handle_mcp_tools_call`` against a mock runner and a sequence of engines.

    The handler builds an engine for TOOL_CALL, then a fresh one for TOOL_RESULT (and
    once more if it has to parse after all); ``engines`` supplies them in order.
    """

    def __init__(
        self,
        monkeypatch: pytest.MonkeyPatch,
        store: SqlAlchemyConversationStore,
        runner_body: bytes,
    ):
        self.store = store
        self.engines: list[_RecordingEngine] = []
        self.built = 0
        self.parses = 0
        self.runner_body = runner_body
        monkeypatch.setattr(
            sessions_mod, "_load_agent_spec_for_session", lambda conv, agent_store: "spec"
        )
        monkeypatch.setattr(sessions_mod, "_build_policy_engine_from_spec", self._build)
        parse = httpx.Response.json

        def counting_parse(response: httpx.Response, **kwargs: Any) -> Any:
            self.parses += 1
            return parse(response, **kwargs)

        monkeypatch.setattr(httpx.Response, "json", counting_parse)

    def _build(
        self,
        spec: object,
        session_id: str,
        conversation_store: object,
        conversation: object = None,
    ) -> PolicyEngine:
        engine = self.engines[min(self.built, len(self.engines) - 1)]
        self.built += 1
        return engine

    async def call(self, monkeypatch: pytest.MonkeyPatch) -> tuple[bytes, dict[str, Any]]:
        def runner(request: httpx.Request) -> httpx.Response:
            assert request.url.path == f"/v1/sessions/{_SESSION_ID}/mcp/execute"
            return httpx.Response(
                200, content=self.runner_body, headers={"content-type": "application/json"}
            )

        async with httpx.AsyncClient(
            transport=httpx.MockTransport(runner), base_url="http://runner.test"
        ) as client:

            async def get_runner(*args: object) -> httpx.AsyncClient:
                return client

            monkeypatch.setattr(sessions_mod, "_get_runner_client", get_runner)
            response = await _handle_mcp_tools_call(
                rpc_id=7,
                session_id=_SESSION_ID,
                params={"name": _TOOL, "arguments": dict(_ARGUMENTS)},
                conversation_store=self.store,
                agent_store=object(),  # type: ignore[arg-type]
                runner_router=None,
            )
        body = bytes(response.body)
        return body, json.loads(body)


def _runner_reply(output: str) -> bytes:
    """The runner's reply, rendered as its ``/mcp/execute`` route renders it."""
    return bytes(JSONResponse(content={"result": {"output": output}}).body)


def _tool_result_contexts(engine: _RecordingEngine) -> list[EvaluationContext]:
    return [ctx for ctx in engine.seen if ctx.phase == Phase.TOOL_RESULT]


_OUTPUT = 'rows: [{"id": 1, "note": "a \\"quoted\\" word"}] caf\u00e9 \u4e2d'
_EXPECTED = {"jsonrpc": "2.0", "id": 7, "result": {"content": [{"type": "text", "text": _OUTPUT}]}}


async def test_relays_the_runner_string_when_no_tool_result_policy_can_see_it(
    monkeypatch: pytest.MonkeyPatch, store: SqlAlchemyConversationStore
) -> None:
    """No TOOL_RESULT policy and content capture off: the reply is relayed unparsed.

    The response carries the runner's serialized string byte for byte, the client
    gets the same JSON as before, and the TOOL_RESULT phase still ran on the
    fresh engine, without the result.
    """
    reply = _runner_reply(_OUTPUT)
    harness = _Harness(monkeypatch, store, reply)
    tool_call_engine, tool_result_engine = _engine(store, _guards()), _engine(store, _guards())
    harness.engines = [tool_call_engine, tool_result_engine]

    body, payload = await harness.call(monkeypatch)

    assert payload == _EXPECTED
    assert harness.parses == 0, "the runner's reply was parsed"
    serialized = reply[len(b'{"result":{"output":') : -2]
    assert serialized in body, "the response doesn't carry the runner's string as it sent it"
    results = _tool_result_contexts(tool_result_engine)
    assert len(results) == 1
    assert results[0].content is _UNREAD_TOOL_RESULT
    assert results[0].request_data == {"name": _TOOL, "arguments": _ARGUMENTS}
    assert not _tool_result_contexts(tool_call_engine)


@pytest.mark.parametrize(
    "on",
    [
        [PhaseSelector(Phase.TOOL_RESULT)],
        [PhaseSelector(Phase.TOOL_RESULT, _TOOL)],
        None,
    ],
    ids=["tool_result", "tool_result-this-tool", "self-selecting"],
)
async def test_parses_when_a_tool_result_policy_can_see_the_result(
    monkeypatch: pytest.MonkeyPatch,
    store: SqlAlchemyConversationStore,
    on: list[PhaseSelector] | None,
) -> None:
    """A policy that could see the result gets it, parsed, as before."""
    harness = _Harness(monkeypatch, store, _runner_reply(_OUTPUT))
    engine = _engine(store, [*_guards(), _result_policy(on)])
    harness.engines = [engine]

    _body, payload = await harness.call(monkeypatch)

    assert payload["result"]["content"][0]["text"] == _OUTPUT.upper()
    assert harness.parses == 1
    results = _tool_result_contexts(engine)
    assert [ctx.content for ctx in results] == [{"result": _OUTPUT}]


async def test_relays_when_the_only_tool_result_policy_selects_another_tool(
    monkeypatch: pytest.MonkeyPatch, store: SqlAlchemyConversationStore
) -> None:
    """A TOOL_RESULT policy for another tool can't see this result."""
    harness = _Harness(monkeypatch, store, _runner_reply(_OUTPUT))
    harness.engines = [
        _engine(store, [_result_policy([PhaseSelector(Phase.TOOL_RESULT, "other__tool")])])
    ]

    _body, payload = await harness.call(monkeypatch)

    assert payload == _EXPECTED
    assert harness.parses == 0


async def test_parses_when_content_capture_is_on(
    monkeypatch: pytest.MonkeyPatch, store: SqlAlchemyConversationStore
) -> None:
    """With content capture on, the TOOL_RESULT span records the real result."""
    monkeypatch.setattr(telemetry, "should_capture_content", lambda: True)
    harness = _Harness(monkeypatch, store, _runner_reply(_OUTPUT))
    engine = _engine(store, _guards())
    harness.engines = [engine]

    _body, payload = await harness.call(monkeypatch)

    assert payload == _EXPECTED
    assert harness.parses == 1
    assert [ctx.content for ctx in _tool_result_contexts(engine)] == [{"result": _OUTPUT}]


async def test_a_tool_result_policy_added_during_the_call_sees_the_result(
    monkeypatch: pytest.MonkeyPatch, store: SqlAlchemyConversationStore
) -> None:
    """The decision is re-made on the fresh TOOL_RESULT engine, under the lock.

    The TOOL_CALL engine has no TOOL_RESULT policy, but one exists by the time
    the result comes back: it must see the parsed result, never the unread one.
    """
    harness = _Harness(monkeypatch, store, _runner_reply(_OUTPUT))
    added = _engine(store, [*_guards(), _result_policy([PhaseSelector(Phase.TOOL_RESULT)])])
    harness.engines = [_engine(store, _guards()), added, added]

    _body, payload = await harness.call(monkeypatch)

    assert payload["result"]["content"][0]["text"] == _OUTPUT.upper()
    assert harness.parses == 1
    assert [ctx.content for ctx in _tool_result_contexts(added)] == [{"result": _OUTPUT}]


@pytest.mark.parametrize(
    ("reply", "expected"),
    [
        (
            b'{"error":{"code":-32000,"message":"tool failed"}}',
            {"error": {"code": -32000, "message": "tool failed"}},
        ),
        (
            b'{"result":{"output":"ok"},"extra":1}',
            {"result": {"content": [{"type": "text", "text": "ok"}]}},
        ),
        (
            b'{"result": {"output": "ok"}}',
            {"result": {"content": [{"type": "text", "text": "ok"}]}},
        ),
    ],
    ids=["error", "extra-member", "other-spacing"],
)
async def test_other_runner_replies_parse_as_before(
    monkeypatch: pytest.MonkeyPatch,
    store: SqlAlchemyConversationStore,
    reply: bytes,
    expected: dict[str, Any],
) -> None:
    """Only the runner's exact ``{"result":{"output":"..."}}`` shape is relayed."""
    harness = _Harness(monkeypatch, store, reply)
    harness.engines = [_engine(store, _guards())]

    _body, payload = await harness.call(monkeypatch)

    assert harness.parses == 1
    for key, value in expected.items():
        assert payload[key] == value


# --- the in-place check of the runner's string ----------------------------------

_ALPHABET = [
    "a",
    '"',
    "\\",
    "\n",
    "\u00e9",
    "\u4e2d",
    "/",
    "\t",
    "\x01",
    "\U0001f600",
    " ",
    "{",
    "}",
]


def _wrapped(text: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": 3, "result": {"content": [{"type": "text", "text": text}]}}


@pytest.mark.parametrize("seed", [1, 2, 3])
def test_any_runner_string_relays_to_the_same_json(seed: int) -> None:
    """Every string the runner can render relays to the JSON the parse path gives."""
    rng = random.Random(seed)
    for _ in range(3000):
        text = "".join(rng.choice(_ALPHABET) for _ in range(rng.randint(0, 120)))
        output_json = _runner_mcp_output_json(_runner_reply(text))
        assert output_json is not None, repr(text)
        body = bytes(_mcp_ok_text_json_response(3, output_json).body)
        assert json.loads(body) == _wrapped(text)
        if text.isascii():
            assert body == json.dumps(_wrapped(text)).encode()


@pytest.mark.parametrize("seed", [4, 5, 6])
def test_a_corrupted_reply_never_relays_another_structure(seed: int) -> None:
    """A reply whose string was tampered with is refused, or still one text block."""
    rng = random.Random(seed)
    edits: list[bytes] = [
        b'"',
        b"\\",
        b'"}',
        b'","isError":true,"x":"',
        b"\\\\",
        b'\\"',
        b'"}]},"id":9,"z":{"a":[{"b":"',
    ]
    for _ in range(3000):
        reply = bytearray(
            _runner_reply("".join(rng.choice(_ALPHABET) for _ in range(rng.randint(1, 90))))
        )
        for _ in range(rng.randint(1, 3)):
            at = rng.randrange(len(b'{"result":{"output":'), len(reply) - 2)
            reply[at : at + 1] = rng.choice(edits)
        output_json = _runner_mcp_output_json(bytes(reply))
        if output_json is None:
            continue
        try:
            payload = json.loads(bytes(_mcp_ok_text_json_response(3, output_json).body))
        except ValueError:
            continue  # malformed, never a forged structure
        assert set(payload) == {"jsonrpc", "id", "result"}, bytes(reply)
        assert payload["id"] == 3 and set(payload["result"]) == {"content"}
        assert len(payload["result"]["content"]) == 1


_BAD_REPLIES: list[tuple[str, bytes]] = [
    ("unescaped-quote", b'{"result":{"output":"a"b"}}'),
    ("quote-after-escaped-backslash", b'{"result":{"output":"a\\\\"b"}}'),
    ("escaped-closing-quote", b'{"result":{"output":"a\\"}}'),
    ("odd-backslash-run", b'{"result":{"output":"\\\\\\"}}'),
    ("long-odd-backslash-run", b'{"result":{"output":"' + b"\\" * 101 + b'"}}'),
    ("not-a-string", b'{"result":{"output":1}}'),
    ("input-required", b'{"result":{"input_required":{}}}'),
    ("error", b'{"error":{"code":1}}'),
    ("extra-member", b'{"result":{"output":"x"},"y":"z"}}'),
    ("truncated", b'{"result":{"output":"}}'),
]


@pytest.mark.parametrize("reply", [r for _, r in _BAD_REPLIES], ids=[n for n, _ in _BAD_REPLIES])
def test_replies_that_are_not_one_output_string_are_refused(reply: bytes) -> None:
    assert _runner_mcp_output_json(reply) is None


@pytest.mark.parametrize(
    "text",
    ["", "\\", '"', "plain prose with no quote", "\\" * 200, 'ends with a quote "', "c:\\path\\"],
    ids=[
        "empty",
        "backslash",
        "quote",
        "prose",
        "long-even-backslash-run",
        "trailing-quote",
        "trailing-backslash",
    ],
)
def test_edge_strings_relay(text: str) -> None:
    output_json = _runner_mcp_output_json(_runner_reply(text))
    assert output_json is not None
    assert json.loads(bytes(_mcp_ok_text_json_response(1, output_json).body)) == {
        "jsonrpc": "2.0",
        "id": 1,
        "result": {"content": [{"type": "text", "text": text}]},
    }


def test_tool_result_policy_check_covers_every_selector_shape(
    store: SqlAlchemyConversationStore,
) -> None:
    """Only policies that could see this tool's result count, plus content capture."""
    may_fire: Callable[[PolicyEngine, str], bool] = orchestration._tool_result_policy_may_fire
    assert not may_fire(_engine(store, _guards()), _TOOL)
    assert not may_fire(_engine(store, [_result_policy([PhaseSelector(Phase.TOOL_CALL)])]), _TOOL)
    assert not may_fire(
        _engine(store, [_result_policy([PhaseSelector(Phase.TOOL_RESULT, "x__y")])]), _TOOL
    )
    assert may_fire(
        _engine(store, [_result_policy([PhaseSelector(Phase.TOOL_RESULT, _TOOL)])]), _TOOL
    )
    assert may_fire(_engine(store, [_result_policy([PhaseSelector(Phase.TOOL_RESULT)])]), _TOOL)
    assert may_fire(_engine(store, [_result_policy(None)]), _TOOL)
