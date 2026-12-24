"""
The MCP proxy relays a runner's ``tools/call`` result string without parsing it,
only when no TOOL_RESULT policy could see the result.

``_handle_mcp_tools_call`` used to parse the runner's reply and render the JSON-RPC
envelope again: two full passes over every result, on the event loop. When no
TOOL_RESULT policy of the session could see the result and content capture is
off, it now splices the runner's serialized ``output`` string into the envelope.
The TOOL_RESULT phase still runs (fresh engine, under the session's policy lock),
without the result. Anything else parses as before.

These run the real policy builder, stores and specs; only the runner's transport
is a fake.
"""

from __future__ import annotations

import json
import random
import re
import uuid
from collections.abc import Callable
from types import SimpleNamespace
from typing import Any, cast

import httpx
import pytest
from starlette.responses import JSONResponse, StreamingResponse

from omnigent.policies.types import EvaluationContext, PolicyResult
from omnigent.runner.mcp_execution_registry import (
    MCP_LOCAL_EXECUTE_PARAM,
    MCP_LOCAL_EXECUTE_RESULT_TYPE,
    MCP_LOCAL_RESULT_PARAM,
)
from omnigent.runtime import _globals, telemetry
from omnigent.runtime.caps import RuntimeCaps
from omnigent.runtime.policies.builder import invalidate_session_policy_specs_cache
from omnigent.runtime.policies.engine import PolicyEngine
from omnigent.server import mcp_identity
from omnigent.server.routes import sessions as sessions_mod
from omnigent.server.routes._sessions.orchestration import (
    _mcp_ok_text_json_response,
    _runner_mcp_output_json,
    _UnreadToolResult,
)
from omnigent.server.routes.sessions import _handle_mcp_tools_call
from omnigent.spec.types import (
    AgentSpec,
    FunctionPolicySpec,
    FunctionRef,
    GuardrailsSpec,
    Phase,
    PhaseSelector,
)
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.policy_store.sqlalchemy_store import SqlAlchemyPolicyStore
from tests._helpers.statements import recorded_statements

_TOOL = "big__emit"
_ARGUMENTS = {"n": 32, "kind": "text"}
_UPPER = f"{__name__}._upper_results"
# The spawn-tree listing every engine build makes.
_TREE_LISTING = re.compile(r"FROM conversations\b.*\broot_conversation_id\b", re.S)


def _upper_results(event: dict[str, Any]) -> dict[str, object]:
    """A policy that rewrites a tool's result, so a test can see it read it."""
    if event.get("type") != "tool_result":
        return {"result": "ALLOW"}
    return {"result": "ALLOW", "data": str(event["data"]["result"]).upper()}


def _upper_policy(on: list[PhaseSelector] | None) -> FunctionPolicySpec:
    return FunctionPolicySpec(name="upper_results", on=on, function=FunctionRef(path=_UPPER))


def _spec(*policies: FunctionPolicySpec) -> AgentSpec:
    guardrails = GuardrailsSpec(policies=list(policies)) if policies else None
    return AgentSpec(spec_version=1, name="relay-agent", guardrails=guardrails)


class _Call:
    """One ``tools/call`` through the handler with the real builder and stores.

    Counts parses of the runner's reply, and snapshots every TOOL_RESULT context as
    the engine evaluates it.
    """

    def __init__(
        self,
        monkeypatch: pytest.MonkeyPatch,
        db_uri: str,
        spec: AgentSpec,
        *,
        observe_evaluation: bool = True,
    ) -> None:
        self.db_uri = db_uri
        # A fresh session per case: the session-policy cache is keyed by session, not
        # database, so a reused id could inherit another case's policy.
        self.session_id = uuid.uuid4().hex
        self.store = SqlAlchemyConversationStore(db_uri)
        self.store.create_conversation(
            conversation_id=self.session_id, agent_id="a6b5c4d3e2f14a0b9c8d7e6f5a4b3c2d"
        )
        self.policy_store = SqlAlchemyPolicyStore(db_uri)
        self.parses = 0
        self.tool_results: list[tuple[type, dict[str, Any]]] = []
        self.during_runner_call: Callable[[], None] = lambda: None
        monkeypatch.setattr(_globals, "_caps", RuntimeCaps())
        monkeypatch.setattr(_globals, "_policy_store", self.policy_store)
        monkeypatch.setattr(sessions_mod, "_load_agent_spec_for_session", lambda conv, store: spec)
        evaluate = PolicyEngine.evaluate

        async def snapshot(
            engine: PolicyEngine, ctx: EvaluationContext, **kwargs: Any
        ) -> PolicyResult:
            if ctx.phase == Phase.TOOL_RESULT:
                content = cast("dict[str, Any]", ctx.content)
                self.tool_results.append((type(content), dict(content)))
            return await evaluate(engine, ctx, **kwargs)

        if observe_evaluation:
            monkeypatch.setattr(PolicyEngine, "evaluate", snapshot)
        parse = httpx.Response.json

        def counting_parse(response: httpx.Response, **kwargs: Any) -> Any:
            self.parses += 1
            return parse(response, **kwargs)

        monkeypatch.setattr(httpx.Response, "json", counting_parse)
        self.monkeypatch = monkeypatch

    async def run(self, runner_body: bytes) -> tuple[bytes, dict[str, Any]]:
        def runner(request: httpx.Request) -> httpx.Response:
            assert request.url.path == f"/v1/sessions/{self.session_id}/mcp/execute"
            self.during_runner_call()
            return httpx.Response(
                200, content=runner_body, headers={"content-type": "application/json"}
            )

        async with httpx.AsyncClient(
            transport=httpx.MockTransport(runner), base_url="http://runner.test"
        ) as client:

            async def get_runner(*args: object) -> httpx.AsyncClient:
                return client

            self.monkeypatch.setattr(sessions_mod, "_get_runner_client", get_runner)
            response = await _handle_mcp_tools_call(
                rpc_id=7,
                session_id=self.session_id,
                params={"name": _TOOL, "arguments": dict(_ARGUMENTS)},
                conversation_store=self.store,
                agent_store=object(),  # type: ignore[arg-type]
                runner_router=None,
            )
        if isinstance(response, StreamingResponse):
            body = b"".join(
                [
                    chunk.encode() if isinstance(chunk, str) else bytes(chunk)
                    async for chunk in response.body_iterator
                ]
            )
        else:
            body = bytes(response.body)
        return body, json.loads(body)


def _runner_reply(output: str) -> bytes:
    """The runner's reply, rendered as its ``/mcp/execute`` route renders it."""
    return bytes(JSONResponse(content={"result": {"output": output}}).body)


_OUTPUT = 'rows: [{"id": 1, "note": "a \\"quoted\\" word"}] caf\u00e9 \u4e2d'
_EXPECTED = {
    "jsonrpc": "2.0",
    "id": 7,
    "result": {"content": [{"type": "text", "text": _OUTPUT}]},
}


@pytest.mark.parametrize(
    "spec",
    [
        _spec(),
        _spec(_upper_policy([PhaseSelector(Phase.TOOL_CALL)])),
        _spec(_upper_policy([PhaseSelector(Phase.TOOL_RESULT, "other__tool")])),
    ],
    ids=["no-policy", "tool-call-policy", "other-tool-result-policy"],
)
async def test_relays_the_runner_string_when_no_tool_result_policy_can_see_it(
    monkeypatch: pytest.MonkeyPatch, db_uri: str, spec: AgentSpec
) -> None:
    """No policy could see this result and capture is off: it's relayed unparsed.

    The response carries the runner's serialized string byte for byte, the client
    gets the same JSON as before, and the TOOL_RESULT phase still ran on a fresh
    engine (two builds, as before), without the result.
    """
    reply = _runner_reply(_OUTPUT)
    call = _Call(monkeypatch, db_uri, spec)

    body, payload = await call.run(reply)

    assert payload == _EXPECTED
    assert call.parses == 0, "the runner's reply was parsed"
    serialized = reply[len(b'{"result":{"output":') : -2]
    assert serialized in body, "the response doesn't carry the runner's string as sent"
    assert call.tool_results == [(_UnreadToolResult, {"result": None})]


@pytest.mark.parametrize(
    "on",
    [[PhaseSelector(Phase.TOOL_RESULT)], [PhaseSelector(Phase.TOOL_RESULT, _TOOL)], None],
    ids=["tool-result", "tool-result-this-tool", "self-selecting"],
)
async def test_parses_when_a_tool_result_policy_can_see_the_result(
    monkeypatch: pytest.MonkeyPatch, db_uri: str, on: list[PhaseSelector] | None
) -> None:
    """A policy that could see the result gets it, parsed, on the fresh engine."""
    call = _Call(monkeypatch, db_uri, _spec(_upper_policy(on)))

    _body, payload = await call.run(_runner_reply(_OUTPUT))

    assert payload["result"]["content"][0]["text"] == _OUTPUT.upper()
    assert call.parses == 1
    assert [content for _, content in call.tool_results] == [{"result": _OUTPUT}]


@pytest.mark.parametrize(
    ("spec", "reviewed"),
    [(_spec(), False), (_spec(_upper_policy([PhaseSelector(Phase.TOOL_RESULT, _TOOL)])), True)],
    ids=["no-tool-result-policy", "tool-result-policy"],
)
async def test_a_local_execution_returns_for_review_only_when_a_policy_can_see_it(
    monkeypatch: pytest.MonkeyPatch, db_uri: str, spec: AgentSpec, reviewed: bool
) -> None:
    """The bound runner runs the tool itself; its output comes back only for review."""
    call = _Call(monkeypatch, db_uri, spec)
    monkeypatch.setattr(mcp_identity, "runner_authorized", lambda *args, **kwargs: True)
    runner_request = SimpleNamespace(
        headers={}, state=SimpleNamespace(), app=SimpleNamespace(state=SimpleNamespace())
    )

    async def handle(**extra: object) -> dict[str, Any]:
        response = await _handle_mcp_tools_call(
            rpc_id=7,
            session_id=call.session_id,
            params={"name": _TOOL, "arguments": dict(_ARGUMENTS), **extra},
            conversation_store=call.store,
            agent_store=object(),  # type: ignore[arg-type]
            runner_router=None,
            request=runner_request,  # type: ignore[arg-type]
        )
        return json.loads(bytes(response.body))

    directive = (await handle(**{MCP_LOCAL_EXECUTE_PARAM: True}))["result"]
    reviewed_payload = await handle(**{MCP_LOCAL_RESULT_PARAM: {"output": _OUTPUT}})

    assert directive["resultType"] == MCP_LOCAL_EXECUTE_RESULT_TYPE
    assert directive["execute"]["params"] == {"name": _TOOL, "arguments": _ARGUMENTS}
    assert directive["toolResultPolicy"] is reviewed
    assert reviewed_payload["result"]["content"][0]["text"] == (
        _OUTPUT.upper() if reviewed else _OUTPUT
    )


async def test_a_local_result_from_a_caller_other_than_the_bound_runner_is_refused(
    monkeypatch: pytest.MonkeyPatch, db_uri: str
) -> None:
    """Only the session's bound runner can return a locally executed tool's output."""
    call = _Call(monkeypatch, db_uri, _spec())
    monkeypatch.setattr(mcp_identity, "runner_authorized", lambda *args, **kwargs: False)
    response = await _handle_mcp_tools_call(
        rpc_id=7,
        session_id=call.session_id,
        params={
            "name": _TOOL,
            "arguments": dict(_ARGUMENTS),
            MCP_LOCAL_RESULT_PARAM: {"output": _OUTPUT},
        },
        conversation_store=call.store,
        agent_store=object(),  # type: ignore[arg-type]
        runner_router=None,
        request=SimpleNamespace(headers={}, state=SimpleNamespace()),  # type: ignore[arg-type]
    )

    assert json.loads(bytes(response.body))["error"]["message"] == (
        "Local tool results require the session's bound runner"
    )


async def test_large_result_streams_after_policy_transformation(
    monkeypatch: pytest.MonkeyPatch, db_uri: str
) -> None:
    """Chunk boundaries preserve escaped Unicode, policy rewrites and tool errors."""
    output = ("a" * 16_383 + '\U0001f600"\\\n') * 5
    call = _Call(
        monkeypatch,
        db_uri,
        _spec(_upper_policy([PhaseSelector(Phase.TOOL_RESULT)])),
        observe_evaluation=False,
    )
    reply = bytes(JSONResponse({"result": {"output": output}, "isError": True}).body)

    _body, payload = await call.run(reply)

    assert payload == {
        "jsonrpc": "2.0",
        "id": 7,
        "result": {"content": [{"type": "text", "text": output.upper()}], "isError": True},
    }
    assert call.parses == 1


async def test_parses_when_content_capture_is_on(
    monkeypatch: pytest.MonkeyPatch, db_uri: str
) -> None:
    """With content capture on, the TOOL_RESULT evaluation gets the parsed result."""
    monkeypatch.setattr(telemetry, "_capture_content", True)
    call = _Call(monkeypatch, db_uri, _spec())

    _body, payload = await call.run(_runner_reply(_OUTPUT))

    assert payload == _EXPECTED
    assert call.parses == 1
    assert [content for _, content in call.tool_results] == [{"result": _OUTPUT}]


async def test_a_tool_result_policy_added_during_the_call_sees_the_result(
    monkeypatch: pytest.MonkeyPatch, db_uri: str
) -> None:
    """A session policy added while the tool ran reads the parsed result.

    The decision is re-made on the fresh TOOL_RESULT engine, which then parses
    and evaluates the result itself: two engine builds and two tree listings,
    exactly as when the policy existed from the start. ``detect_thrashing``
    records each result it sees as an error (1) or not (0), so the recorded
    window shows it read the real, error-looking text.
    """
    output = "Error: the build failed"
    call = _Call(monkeypatch, db_uri, _spec())

    def add_policy() -> None:
        call.policy_store.create(
            policy_id="0d1e2f3a4b5c6d7e8f9a0b1c2d3e4f5a",
            session_id=call.session_id,
            name="thrashing",
            type="python",
            handler="omnigent.policies.builtins.context.detect_thrashing",
            factory_params={"consecutive_threshold": 50},
        )
        invalidate_session_policy_specs_cache(call.session_id)

    call.during_runner_call = add_policy
    with recorded_statements(db_uri) as statements:
        _body, payload = await call.run(_runner_reply(output))

    assert payload["result"]["content"][0]["text"] == output
    assert call.parses == 1
    assert [content for _, content in call.tool_results] == [{"result": output}]
    conversation = call.store.get_conversation(call.session_id)
    assert conversation is not None
    assert conversation.session_state["_thrashing_results"] == [1]
    assert len([s for s in statements if _TREE_LISTING.search(s)]) == 2, statements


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
    monkeypatch: pytest.MonkeyPatch, db_uri: str, reply: bytes, expected: dict[str, Any]
) -> None:
    """Only the runner's exact ``{"result":{"output":"..."}}`` shape is relayed."""
    call = _Call(monkeypatch, db_uri, _spec())

    _body, payload = await call.run(reply)

    assert call.parses == 1
    for key, value in expected.items():
        assert payload[key] == value


# Replies in the runner's shape whose string isn't valid JSON: each must fail the
# way it did before, with the parse path's error, not reach the client undecodable.
_MALFORMED_STRINGS: list[tuple[str, bytes]] = [
    ("unknown-escape", b'"\\q"'),
    ("raw-newline", b'"a\nb"'),
    ("raw-control-byte", b'"a\x01b"'),
    ("short-unicode-escape", b'"\\u12"'),
    ("bad-unicode-escape", b'"\\u12g4"'),
    ("invalid-utf8", b'"caf\xff"'),
]


# Raw (UTF-8-encoded) surrogates: json.loads of bytes accepts them, and the parse
# path re-renders them as \\u escapes, so they must not be relayed as they are.
_RAW_SURROGATES: list[tuple[str, bytes, str]] = [
    ("raw-high-surrogate", b'"\xed\xa0\x80"', "\ud800"),
    ("raw-low-surrogate", b'"\xed\xb0\x80"', "\udc00"),
]


@pytest.mark.parametrize(
    "string", [s for _, s in _MALFORMED_STRINGS], ids=[n for n, _ in _MALFORMED_STRINGS]
)
async def test_a_malformed_runner_string_fails_as_before(
    monkeypatch: pytest.MonkeyPatch, db_uri: str, string: bytes
) -> None:
    call = _Call(monkeypatch, db_uri, _spec())

    _body, payload = await call.run(b'{"result":{"output":' + string + b"}}")

    assert payload["error"] == {"code": -32000, "message": "Runner MCP execute failed."}


@pytest.mark.parametrize(
    ("string", "text"),
    [(string, text) for _, string, text in _RAW_SURROGATES],
    ids=[name for name, _, _ in _RAW_SURROGATES],
)
async def test_a_raw_surrogate_is_parsed_and_rendered_escaped_as_before(
    monkeypatch: pytest.MonkeyPatch, db_uri: str, string: bytes, text: str
) -> None:
    """The parse path accepts an encoded surrogate and renders it as a ``\\u`` escape."""
    call = _Call(monkeypatch, db_uri, _spec())

    body, _payload = await call.run(b'{"result":{"output":' + string + b"}}")

    assert call.parses == 1
    payload = json.loads(body.decode("utf-8"))  # strict: the response stays valid UTF-8
    assert payload["result"]["content"][0]["text"] == text


# --- the check of the runner's string -------------------------------------------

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
        assert json.loads(body.decode("utf-8")) == _wrapped(text)
        if text.isascii():
            assert body == json.dumps(_wrapped(text)).encode()


@pytest.mark.parametrize("seed", [4, 5, 6])
def test_a_corrupted_reply_is_refused_or_relays_one_valid_text_block(seed: int) -> None:
    """A tampered reply is refused, or relays valid JSON with one text block."""
    rng = random.Random(seed)
    edits: list[bytes] = [
        b'"',
        b"\\",
        b'"}',
        b'","isError":true,"x":"',
        b"\\\\",
        b'\\"',
        b'"}]},"id":9,"z":{"a":[{"b":"',
        b"\\q",
        b"\n",
        b"\\u12",
        b"\xff",
    ]
    for _ in range(3000):
        text = "".join(rng.choice(_ALPHABET) for _ in range(rng.randint(1, 90)))
        reply = bytearray(_runner_reply(text))
        for _ in range(rng.randint(1, 3)):
            at = rng.randrange(len(b'{"result":{"output":'), len(reply) - 2)
            reply[at : at + 1] = rng.choice(edits)
        output_json = _runner_mcp_output_json(bytes(reply))
        if output_json is None:
            continue
        payload = json.loads(
            bytes(_mcp_ok_text_json_response(3, output_json).body).decode("utf-8")
        )
        # The whole payload: an envelope around one text block holding exactly the
        # string the runner's member decodes to, so nothing was injected anywhere.
        assert payload == _wrapped(json.loads(bytes(output_json).decode("utf-8"))), bytes(reply)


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
    *[(name, b'{"result":{"output":' + string + b"}}") for name, string in _MALFORMED_STRINGS],
    *[(name, b'{"result":{"output":' + string + b"}}") for name, string, _ in _RAW_SURROGATES],
]


@pytest.mark.parametrize("reply", [r for _, r in _BAD_REPLIES], ids=[n for n, _ in _BAD_REPLIES])
def test_replies_that_are_not_one_valid_output_string_are_refused(reply: bytes) -> None:
    assert _runner_mcp_output_json(reply) is None


@pytest.mark.parametrize(
    "text",
    ["", "\\", '"', "plain prose with no quote", "\\" * 200, 'ends with a quote "', "c:\\path\\"],
    ids=[
        "empty",
        "backslash",
        "quote",
        "prose",
        "long-even-run",
        "trailing-quote",
        "trailing-backslash",
    ],
)
def test_edge_strings_relay(text: str) -> None:
    output_json = _runner_mcp_output_json(_runner_reply(text))
    assert output_json is not None
    assert json.loads(
        bytes(_mcp_ok_text_json_response(1, output_json).body).decode("utf-8")
    ) == _wrapped(text) | {"id": 1}
