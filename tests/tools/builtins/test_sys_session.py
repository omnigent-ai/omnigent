"""
Unit tests for ``sys_session_get_history`` and ``sys_session_close``.

These cover the two tools added in 13a alongside the existing
``sys_session_send`` / ``sys_session_list`` family. The tests build a
real :class:`SqlAlchemyConversationStore` over a temp SQLite DB and
monkeypatch the ``omnigent.runtime`` accessors so the tools see them.

The tasks table has been removed. ``_resolve_parent_conversation_id``
now reads ``ctx.conversation_id`` directly instead of looking up the
task row, so the fixture only needs a parent conversation and a child.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from typing import Any

import pytest

from omnigent.entities.conversation import (
    ErrorData,
    FunctionCallData,
    FunctionCallOutputData,
    MessageData,
    NewConversationItem,
)
from omnigent.runtime import pending_elicitations
from omnigent.runtime.prompt import SUBAGENT_WAKE_NOTICE_SHAPE
from omnigent.spec.types import AgentSpec, ExecutorSpec
from omnigent.stores.conversation_store.sqlalchemy_store import (
    SqlAlchemyConversationStore,
)
from omnigent.tools.base import ToolContext
from omnigent.tools.builtins.spawn import (
    _CLOSED_TITLE_INFIX,
    _HISTORY_DEFAULT_TAIL,
    _HISTORY_MAX_TAIL,
    _HISTORY_MAX_TOTAL_CHARS,
    SysSessionCloseTool,
    SysSessionGetHistoryTool,
    SysSessionListTool,
    SysSessionSendTool,
)
from omnigent.util.session_lifecycle import CLOSED_LABEL_KEY, CLOSED_LABEL_VALUE
from tests._helpers.child_questions import question_event, question_family


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "scenario",
    [
        "direct",
        "sibling",
        "grandchild",
        "mirror",
        "stale",
        "permission",
        "generation",
        "content",
        "reused",
        "metadata_type",
        "question_count",
        "question_options",
        "question_text",
        "question_extra",
        "question_depth",
        "answer_text",
        "answer_unicode",
        "answer_count",
        "answer_array",
    ],
)
async def test_answer_question_authority(
    db_uri: str, scenario: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.tools.builtins.spawn import SysSessionAnswerQuestionTool

    async with question_family(db_uri, "claude-native") as family:
        caller_id = family.parent_id
        if scenario == "sibling":
            caller_id = family.store.create_conversation(
                kind="sub_agent", parent_conversation_id=family.parent_id, title="worker:sibling"
            ).id
        if scenario == "grandchild":
            family.child_id = family.store.create_conversation(
                kind="sub_agent",
                parent_conversation_id=family.child_id,
                title="worker:grandchild",
                agent_id=family.store.get_conversation(family.child_id).agent_id,
                harness_override="claude-native",
            ).id
        event = question_event("claude-native", "Color?", ["Blue"])
        if scenario == "metadata_type":
            event["params"]["extra"] = {"value": False}
        questions = event["params"]["ask_user_question"]["questions"]
        if scenario == "question_count":
            questions.extend(
                question_event("claude-native", str(index), ["Blue"])["params"][
                    "ask_user_question"
                ]["questions"][0]
                for index in range(32)
            )
        if scenario == "question_options":
            questions[0]["options"] = [{"label": str(index)} for index in range(33)]
        if scenario == "question_text":
            questions[0]["question"] = "x" * 16001
        if scenario == "question_extra":
            event["params"]["extra"] = "x" * 16001
        if scenario == "question_depth":
            nested = []
            for _ in range(18):
                nested = [nested]
            event["params"]["extra"] = nested
        encode_json = json.dumps

        def encode_bounded(value: Any, *args: Any, **kwargs: Any) -> str:
            if isinstance(value, dict):
                if (
                    scenario.startswith("question_")
                    and value.get("ask_user_question") is event["params"]["ask_user_question"]
                ):
                    pytest.fail("Oversized question reached JSON encoding")
                if scenario.startswith("answer_") and (
                    "Color?" in value or (scenario == "answer_count" and len(value) == 33)
                ):
                    pytest.fail("Oversized answer reached JSON encoding")
            return encode_json(value, *args, **kwargs)

        if scenario.startswith(("question_", "answer_")):
            monkeypatch.setattr(json, "dumps", encode_bounded)
        if scenario == "permission":
            event["params"]["tool_name"] = "Bash"
        await family.offer(event, "claude-native")
        if scenario.startswith("question_"):
            assert not family.deliveries
            pending = pending_elicitations.lookup("question", conversation_id=family.child_id)
            assert pending is not None and "assigned_parent" not in pending[1]["params"]
            response = await family.client.post(
                f"/v1/sessions/{family.child_id}/elicitations/question/resolve",
                json={"action": "decline"},
            )
            assert response.status_code == 202, response.text
            assert pending_elicitations.lookup("question", conversation_id=family.child_id) is None
            return
        generation = family.deliveries[-1]["generation"] if family.deliveries else "missing"
        if scenario == "reused":
            assert await family.answer() == {"status": "answered"}
            await family.offer(event, "claude-native")
            assert family.deliveries[-1]["generation"] != generation
        if scenario == "mirror":
            event["params"]["target_session_id"] = family.parent_id
            pending_elicitations.record_publish(family.child_id, event)
        if scenario == "metadata_type":
            event["params"]["extra"] = {"value": 0}
            pending_elicitations.record_publish(family.child_id, event)
        if scenario == "stale":
            pending_elicitations.resolve(family.child_id, "question")
        content = {"Wrong key" if scenario == "content" else "Color?": "Blue"}
        if scenario == "answer_text":
            content = {"Color?": "x" * 16001}
        if scenario == "answer_unicode":
            content = {"Color?": "\u2603" * 3000}
        if scenario == "answer_count":
            content = {str(index): "Blue" for index in range(33)}
        if scenario == "answer_array":
            content = {"Color?": ["Blue"] * 513}
        result = json.loads(
            await SysSessionAnswerQuestionTool().dispatch_async(
                parent_task_id="task",
                parent_conversation_id=caller_id,
                agent_id="agent",
                agent_name="parent",
                workspace_path=None,
                arguments=json.dumps(
                    {
                        "conversation_id": family.child_id,
                        "elicitation_id": "question",
                        "generation": "old" if scenario == "generation" else generation,
                        "action": "answer",
                        "content": content,
                    }
                ),
            )
        )
        if scenario == "direct":
            assert result == {"status": "answered"}
            assert pending_elicitations.lookup("question", conversation_id=family.child_id) is None
        else:
            expected_error = (
                "not_direct_child"
                if scenario in ("sibling", "grandchild")
                else "invalid_content"
                if scenario == "content" or scenario.startswith("answer_")
                else "stale"
            )
            assert result == {"error": expected_error}
            if scenario.startswith("answer_") or scenario == "metadata_type":
                pending = pending_elicitations.lookup("question", conversation_id=family.child_id)
                assert pending is not None
                if scenario != "metadata_type":
                    assert "assigned_parent" in pending[1]["params"]
                response = await family.client.post(
                    f"/v1/sessions/{family.child_id}/elicitations/question/resolve",
                    json={"action": "accept", "content": {"Color?": "Blue"}},
                )
                assert response.status_code == 202, response.text
                assert (
                    pending_elicitations.lookup("question", conversation_id=family.child_id)
                    is None
                )


@dataclass
class _Fixture:
    """
    Bundle of stores + ids + ctx the test cases reuse.

    Built per-test by :func:`session_fixture` so each test gets an
    independent SQLite database, a parent conversation, and a child
    conversation titled ``"researcher:auth"`` parented by the parent
    conversation.

    ``_resolve_parent_conversation_id`` reads ``ctx.conversation_id``
    directly (tasks table removed), so the fixture sets that field
    instead of creating a task row.

    :param conv_store: Conversation store under test.
    :param parent_conv_id: Parent conversation id.
    :param child_conv_id: Child conversation id (titled
        ``"researcher:auth"`` under the parent).
    :param ctx: Pre-built :class:`ToolContext` carrying
        ``conversation_id=parent_conv_id``.
    """

    conv_store: SqlAlchemyConversationStore
    parent_conv_id: str
    child_conv_id: str
    ctx: ToolContext


@pytest.fixture(autouse=True)
def _clean_pending_elicitations_index() -> Iterator[None]:
    """
    Reset the process-global pending-elicitations index around each test.

    ``SysSessionGetHistoryTool`` now reads this index to append parked
    elicitations to its output. Without a reset, an entry recorded by
    one peek test would inflate another's item count (the existing
    ``len(items) == 2`` assertions would break).
    """
    pending_elicitations.reset_for_tests()
    yield
    pending_elicitations.reset_for_tests()


@pytest.fixture()
def session_fixture(
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[_Fixture]:
    """
    Build the per-test database state and patch the runtime accessors.

    Creates a parent conversation and a child conversation titled
    ``"researcher:auth"`` parented by the parent. Adds two items to the
    child (one user message, one assistant message). Monkeypatches
    ``omnigent.runtime.get_conversation_store`` so the tool's
    late-bound lookups resolve to the test store.

    ``_resolve_parent_conversation_id`` reads ``ctx.conversation_id``
    directly (tasks table removed), so the fixture sets that field on
    the :class:`ToolContext` instead of creating a task row.

    :param db_uri: Per-test SQLite URI from ``tests/conftest.py``.
    :param monkeypatch: pytest fixture for late-bound runtime patches.
    :yields: A :class:`_Fixture` the test reads from.
    """
    conv_store = SqlAlchemyConversationStore(db_uri)

    parent_conv = conv_store.create_conversation(kind="default")
    child_conv = conv_store.create_conversation(
        kind="sub_agent",
        title="researcher:auth",
        parent_conversation_id=parent_conv.id,
    )
    conv_store.append(
        child_conv.id,
        [
            NewConversationItem(
                type="message",
                response_id="resp_test_1",
                data=MessageData(
                    role="user",
                    content=[{"type": "input_text", "text": "find the auth bug"}],
                ),
            ),
            NewConversationItem(
                type="message",
                response_id="resp_test_1",
                data=MessageData(
                    role="assistant",
                    content=[{"type": "output_text", "text": "looking at handlers.py"}],
                    agent="researcher",
                ),
            ),
        ],
    )

    # The tools' invoke() does ``from omnigent.runtime import
    # get_conversation_store`` per call (lazy bind), so patching the
    # runtime module's attribute is sufficient.
    monkeypatch.setattr("omnigent.runtime.get_conversation_store", lambda: conv_store)

    # conversation_id is the canonical parent session id; _resolve_parent_conversation_id
    # reads ctx.conversation_id directly (tasks table removed).
    ctx = ToolContext(
        task_id="task_placeholder",
        agent_id="2759f8a97fd91216cb3e0d7a1f60c7f6",
        conversation_id=parent_conv.id,
    )

    yield _Fixture(
        conv_store=conv_store,
        parent_conv_id=parent_conv.id,
        child_conv_id=child_conv.id,
        ctx=ctx,
    )


# ── Schema tests ──────────────────────────────────────────


def test_send_schema_advertises_plain_string_and_purpose_object_args() -> None:
    """
    ``sys_session_send`` accepts either the stable string contract or an object.

    This catches the Nessie regression where its policy required
    ``args.purpose`` but the tool schema only advertised ``args`` as a string,
    causing models to emit policy-denied calls for legitimate review helpers.
    Keeping the string branch verifies the shared tool remains compatible with
    non-Nessie agents.
    """
    tool = SysSessionSendTool(
        {"claude": AgentSpec(spec_version=1, name="claude", description="Review helper.")}
    )

    params = tool.get_schema()["function"]["parameters"]
    args_schema = params["properties"]["args"]

    # Only ``args`` is universally required now: the unified tool accepts
    # either (agent + title) named mode OR session_id mode, so agent/title
    # moved out of ``required`` (the handler enforces the one-of split).
    # session_id is advertised as the by-id-mode addressing field.
    assert params["required"] == ["args"]
    assert "session_id" in params["properties"]
    assert args_schema["anyOf"][0] == {"type": "string"}
    object_schema = args_schema["anyOf"][1]
    assert object_schema["type"] == "object"
    # ``model`` is optional dispatch metadata — only ``input`` may be
    # required, or plain-string sends would break.
    assert object_schema["required"] == ["input"]
    assert object_schema["additionalProperties"] is False
    assert set(object_schema["properties"]) == {
        "input",
        "purpose",
        "model",
        "reasoning_effort",
        "file_ids",
        "cost_budget",
    }
    assert "dispatch metadata" in object_schema["properties"]["purpose"]["description"]
    # The model property must say it is create-time-only and optional,
    # so the LLM doesn't attach it to continuation sends.
    model_desc = object_schema["properties"]["model"]["description"]
    assert object_schema["properties"]["model"]["type"] == "string"
    assert "CREATES" in model_desc
    assert "harness default" in model_desc


def _object_branch_props(tool: SysSessionSendTool) -> set[str]:
    """Return the property names of the object branch of ``args``."""
    params = tool.get_schema()["function"]["parameters"]
    object_schema = next(
        b for b in params["properties"]["args"]["anyOf"] if b.get("type") == "object"
    )
    return set(object_schema["properties"])


def test_send_schema_gates_harness_field_behind_allowlist_opt_in() -> None:
    """
    ``args.harness`` is advertised ONLY when a sub-agent opts in.

    Per design D.4 the runtime harness override is allowlist-gated: the
    schema exposes ``harness`` only when at least one declared sub-agent
    declares a non-empty ``executor.config.allowed_harnesses``. A sub-agent
    without that opt-in keeps the base ``{input, purpose, model, file_ids}``
    args object, so the orchestrator never sees a harness knob it cannot use.
    This mirrors the per-child dispatch guard in tool_dispatch.py — the two
    gates must agree on what "opted in" means.
    """
    # Not opted in: a plain sub-agent (no allowed_harnesses) → base schema.
    plain = SysSessionSendTool(
        {"claude": AgentSpec(spec_version=1, name="claude", description="Review helper.")}
    )
    assert _object_branch_props(plain) == {
        "input",
        "purpose",
        "model",
        "reasoning_effort",
        "file_ids",
        "cost_budget",
    }

    # Opted in: a sub-agent whose executor.config.allowed_harnesses declares a
    # non-empty allowlist (the polly/debby `codex`/`opencode` worker shape) →
    # the schema adds the gated `harness` field.
    opted_in_spec = AgentSpec(
        spec_version=1,
        name="codex",
        description="Codex coding sub-agent.",
        executor=ExecutorSpec(
            type="omnigent",
            config={
                "harness": "codex-native",
                "allowed_harnesses": ["codex-native", "opencode-native"],
            },
        ),
    )
    opted_in = SysSessionSendTool({"codex": opted_in_spec})
    assert _object_branch_props(opted_in) == {
        "input",
        "purpose",
        "model",
        "reasoning_effort",
        "file_ids",
        "harness",
        "cost_budget",
    }
    object_schema = next(
        b
        for b in opted_in.get_schema()["function"]["parameters"]["properties"]["args"]["anyOf"]
        if b.get("type") == "object"
    )
    assert "allowed_harnesses" in object_schema["properties"]["harness"]["description"]
    # additionalProperties stays closed even with the extra gated field, so a
    # spurious arg is still rejected by validation.
    assert object_schema["additionalProperties"] is False

    # Mixed: one opted-in sub-agent among several opts the whole tool's schema
    # in — the dispatch guard still rejects harness for the non-opted children.
    mixed = SysSessionSendTool(
        {
            "claude": AgentSpec(spec_version=1, name="claude", description="Review helper."),
            "codex": opted_in_spec,
        }
    )
    assert _object_branch_props(mixed) == {
        "input",
        "purpose",
        "model",
        "reasoning_effort",
        "file_ids",
        "harness",
        "cost_budget",
    }


def test_send_description_announces_wake_notice() -> None:
    """
    The dispatch tool tells the model the exact wake notice the runtime
    posts when a child finishes, so the notice is recognised as
    runtime-originated instead of read as a user-typed instruction.
    """
    tool = SysSessionSendTool(
        {"claude": AgentSpec(spec_version=1, name="claude", description="Review helper.")}
    )
    desc = tool.get_schema()["function"]["description"]
    assert SUBAGENT_WAKE_NOTICE_SHAPE in desc
    assert "not from a person" in desc


def test_peek_schema_required_fields_and_no_extra_props() -> None:
    """
    The ``sys_session_get_history`` schema requires ``conversation_id``
    and rejects unknown properties.

    A regression here would either let the LLM omit the required
    arg (the tool would error at parse time, but schema-wide
    enforcement catches it earlier) or accept arbitrary extras
    (which the validator must drop, not pass through to the
    handler).
    """
    schema = SysSessionGetHistoryTool().get_schema()
    params = schema["function"]["parameters"]
    assert params["required"] == ["conversation_id"]
    assert params["additionalProperties"] is False
    assert set(params["properties"].keys()) == {
        "conversation_id",
        "tail_items",
        "before",
        "after",
        "item_type",
        "content_max_chars",
        "content_offset_chars",
    }
    assert params["properties"]["item_type"]["enum"] == [
        "message",
        "function_call",
        "function_call_output",
        "error",
        "reasoning",
        "compaction",
        "native_tool",
        "resource_event",
        "routing_decision",
        "slash_command",
        "terminal_command",
    ]


def test_peek_schema_tail_items_bounds() -> None:
    """
    ``tail_items`` is integer with ``minimum=1`` and ``maximum=50``.

    The 50 ceiling matches ``_HISTORY_MAX_TAIL`` and prevents the LLM
    from requesting an unbounded slice that would balloon the
    parent's prompt. The 1 floor prevents zero/negative values
    that the handler would otherwise have to special-case.
    """
    tail_schema = SysSessionGetHistoryTool().get_schema()["function"]["parameters"]["properties"][
        "tail_items"
    ]
    assert tail_schema["type"] == "integer"
    assert tail_schema["minimum"] == 1
    assert tail_schema["maximum"] == _HISTORY_MAX_TAIL


def test_peek_schema_content_limit_is_bounded() -> None:
    """History can request a larger item without making the limit unbounded."""
    content_schema = SysSessionGetHistoryTool().get_schema()["function"]["parameters"][
        "properties"
    ]["content_max_chars"]
    assert content_schema["type"] == "integer"
    assert content_schema["minimum"] == 1
    # A narrow read may spend the whole prompt budget on one item so a
    # long sub-agent result stays reachable in full.
    assert content_schema["maximum"] == _HISTORY_MAX_TOTAL_CHARS


def test_peek_schema_content_offset_is_non_negative() -> None:
    """The paging offset accepts any non-negative integer."""
    offset_schema = SysSessionGetHistoryTool().get_schema()["function"]["parameters"][
        "properties"
    ]["content_offset_chars"]
    assert offset_schema["type"] == "integer"
    assert offset_schema["minimum"] == 0
    # No maximum: an offset past the end just yields an empty field.
    assert "maximum" not in offset_schema


@pytest.mark.parametrize(
    ("arguments", "expected_error"),
    [
        ({"before": ""}, "before must be a non-empty string"),
        ({"before": "   "}, "before must be a non-empty string"),
        ({"before": 7}, "before must be a non-empty string"),
        ({"after": ""}, "after must be a non-empty string"),
        ({"after": None, "before": " item_001 "}, None),
        ({"before": "item_001", "after": "item_002"}, "before and after cannot be used together"),
        ({"item_type": "invalid"}, "item_type must be one of:"),
        ({"item_type": 3}, "item_type must be one of:"),
    ],
)
def test_peek_validates_cursor_and_type_arguments(
    session_fixture: _Fixture,
    arguments: dict[str, object],
    expected_error: str | None,
) -> None:
    if expected_error is None and isinstance(arguments.get("before"), str):
        cursor = session_fixture.conv_store.list_items(session_fixture.child_conv_id).last_id
        assert cursor is not None
        arguments = {**arguments, "before": f" {cursor} "}
    payload = json.loads(
        SysSessionGetHistoryTool().invoke(
            json.dumps({"conversation_id": session_fixture.child_conv_id, **arguments}),
            session_fixture.ctx,
        )
    )
    if expected_error is not None:
        assert expected_error in payload["error"]
    else:
        assert "error" not in payload


def test_peek_pages_backwards_with_first_id_and_has_more(session_fixture: _Fixture) -> None:
    """before pages walk older history, returning each page chronologically."""
    session_fixture.conv_store.append(
        session_fixture.child_conv_id,
        [
            NewConversationItem(
                type="message",
                response_id="resp_history_pages",
                data=MessageData(
                    role="assistant",
                    agent="researcher",
                    content=[{"type": "output_text", "text": str(i)}],
                ),
            )
            for i in range(7)
        ],
    )
    tool = SysSessionGetHistoryTool()

    def read(**extra: object) -> dict[str, Any]:
        return json.loads(
            tool.invoke(
                json.dumps(
                    {
                        "conversation_id": session_fixture.child_conv_id,
                        "tail_items": 3,
                        **extra,
                    }
                ),
                session_fixture.ctx,
            )
        )

    newest = read()
    older = read(before=newest["first_id"])
    oldest = read(before=older["first_id"])
    assert newest["has_more"] is True
    assert older["has_more"] is True
    assert oldest["has_more"] is False
    assert [item["content"] for item in oldest["items"] + older["items"] + newest["items"]] == [
        "find the auth bug",
        "looking at handlers.py",
        "0",
        "1",
        "2",
        "3",
        "4",
        "5",
        "6",
    ]
    assert oldest["first_id"] == oldest["items"][0]["id"]
    assert newest["last_id"] == newest["items"][-1]["id"]


def test_peek_pages_forward_and_filters_item_type(session_fixture: _Fixture) -> None:
    """after pages are chronological, and type filtering skips other items."""
    first = session_fixture.conv_store.list_items(session_fixture.child_conv_id, order="asc")
    session_fixture.conv_store.append(
        session_fixture.child_conv_id,
        [
            NewConversationItem(
                type="function_call",
                response_id="resp_forward_poll",
                data=FunctionCallData(
                    agent="researcher", name="search", arguments="{}", call_id="call_1"
                ),
            ),
            NewConversationItem(
                type="message",
                response_id="resp_forward_poll",
                data=MessageData(
                    role="assistant",
                    agent="researcher",
                    content=[{"type": "output_text", "text": "new"}],
                ),
            ),
            NewConversationItem(
                type="message",
                response_id="resp_forward_poll",
                data=MessageData(
                    role="assistant",
                    agent="researcher",
                    content=[{"type": "output_text", "text": "newer"}],
                ),
            ),
        ],
    )
    tool = SysSessionGetHistoryTool()

    def read(cursor: str) -> dict[str, Any]:
        return json.loads(
            tool.invoke(
                json.dumps(
                    {
                        "conversation_id": session_fixture.child_conv_id,
                        "tail_items": 1,
                        "after": cursor,
                        "item_type": "message",
                    }
                ),
                session_fixture.ctx,
            )
        )

    first_cursor = first.last_id
    assert first_cursor is not None
    first_poll = read(first_cursor)
    second_poll = read(first_poll["last_id"])
    assert [item["content"] for item in first_poll["items"]] == ["new"]
    assert first_poll["has_more"] is True
    assert [item["content"] for item in second_poll["items"]] == ["newer"]
    assert second_poll["has_more"] is False
    assert first_poll["first_id"] == first_poll["last_id"]


def test_peek_maps_stale_cursor(session_fixture: _Fixture) -> None:
    foreign_cursor = session_fixture.conv_store.append(
        session_fixture.parent_conv_id,
        [
            NewConversationItem(
                type="message",
                response_id="resp_foreign_cursor",
                data=MessageData(role="user", content=[{"type": "input_text", "text": "x"}]),
            )
        ],
    )[0].id
    payload = json.loads(
        SysSessionGetHistoryTool().invoke(
            json.dumps(
                {
                    "conversation_id": session_fixture.child_conv_id,
                    "before": foreign_cursor,
                }
            ),
            session_fixture.ctx,
        )
    )
    assert payload["error"] == "stale_cursor"
    assert payload["conversation_id"] == session_fixture.child_conv_id
    assert "no longer exists" in payload["detail"]


@pytest.mark.parametrize("filtered", [False, True], ids=["before-cursor", "item-type"])
def test_peek_omits_pending_elicitation_on_historical_or_filtered_reads(
    session_fixture: _Fixture, filtered: bool
) -> None:
    pending_elicitations.record_publish(
        session_fixture.child_conv_id,
        {
            "type": "response.elicitation_request",
            "elicitation_id": "elicit_history",
            "params": {"mode": "form", "message": "Waiting", "requestedSchema": {}},
        },
    )
    if filtered:
        read_args: dict[str, object] = {"item_type": "message"}
    else:
        cursor = session_fixture.conv_store.list_items(session_fixture.child_conv_id).last_id
        assert cursor is not None
        read_args = {"before": cursor}
    payload = json.loads(
        SysSessionGetHistoryTool().invoke(
            json.dumps({"conversation_id": session_fixture.child_conv_id, **read_args}),
            session_fixture.ctx,
        )
    )
    assert all(item["type"] != "pending_elicitation" for item in payload["items"])


def test_peek_error_projection_includes_id_and_timestamp(session_fixture: _Fixture) -> None:
    stored = session_fixture.conv_store.append(
        session_fixture.child_conv_id,
        [
            NewConversationItem(
                type="error",
                response_id="resp_error_history",
                data=ErrorData(source="execution", code="run_failed", message="could not finish"),
            )
        ],
    )[0]
    payload = json.loads(
        SysSessionGetHistoryTool().invoke(
            json.dumps({"conversation_id": session_fixture.child_conv_id, "tail_items": 1}),
            session_fixture.ctx,
        )
    )
    assert payload["items"] == [
        {
            "type": "error",
            "code": "run_failed",
            "message": "could not finish",
            "id": stored.id,
            "created_at": stored.created_at,
        }
    ]


def test_peek_appends_pending_only_at_after_cursor_tip(session_fixture: _Fixture) -> None:
    pending_elicitations.record_publish(
        session_fixture.child_conv_id,
        {
            "type": "response.elicitation_request",
            "elicitation_id": "elicit_after_tip",
            "params": {"mode": "form", "message": "Waiting", "requestedSchema": {}},
        },
    )
    cursor = session_fixture.conv_store.list_items(session_fixture.child_conv_id).last_id
    assert cursor is not None
    tool = SysSessionGetHistoryTool()

    def read(**extra: object) -> dict[str, Any]:
        return json.loads(
            tool.invoke(
                json.dumps(
                    {"conversation_id": session_fixture.child_conv_id, "tail_items": 1, **extra}
                ),
                session_fixture.ctx,
            )
        )

    at_tip = read(after=cursor)
    assert at_tip["items"][0]["type"] == "pending_elicitation"
    assert at_tip["first_id"] is None
    assert at_tip["last_id"] is None

    session_fixture.conv_store.append(
        session_fixture.child_conv_id,
        [
            NewConversationItem(
                type="message",
                response_id="resp_after_more",
                data=MessageData(
                    role="user", content=[{"type": "input_text", "text": f"new {index}"}]
                ),
            )
            for index in range(2)
        ],
    )
    more = read(after=cursor)
    assert more["has_more"] is True
    assert all(item["type"] != "pending_elicitation" for item in more["items"])


def test_close_schema_required_fields_and_no_extra_props() -> None:
    """
    The ``sys_session_close`` schema requires ``conversation_id``
    only — no ``tail_items``, no extras.

    Close has a smaller surface than peek (no slice argument);
    extending the schema later would be additive, but a regression
    that introduced an unintended property would expose the LLM
    to ambiguity and is worth catching.
    """
    schema = SysSessionCloseTool().get_schema()
    params = schema["function"]["parameters"]
    assert params["required"] == ["conversation_id"]
    assert params["additionalProperties"] is False
    assert set(params["properties"].keys()) == {"conversation_id"}


# ── Peek invoke tests ─────────────────────────────────────


def test_peek_returns_items_chronological(session_fixture: _Fixture) -> None:
    """
    Peek returns the child's items in chronological order with
    each one projected through the same activity shape used by
    ``check_task``.

    Two items were inserted (user → assistant). The list_items
    call uses ``order="desc"`` so peek must reverse the result —
    a regression that forgot the reverse would surface here as the
    user message appearing AFTER the assistant.
    """
    tool = SysSessionGetHistoryTool()
    raw = tool.invoke(
        json.dumps({"conversation_id": session_fixture.child_conv_id}),
        session_fixture.ctx,
    )
    payload = json.loads(raw)

    assert payload["conversation_id"] == session_fixture.child_conv_id
    assert payload["agent"] == "researcher"
    assert payload["title"] == "auth"
    items = payload["items"]
    # Two items inserted in the fixture, both should appear.
    assert len(items) == 2

    # Chronological: user first, assistant second. Activity
    # projection sets ``role`` directly from MessageData.role.
    assert items[0]["role"] == "user"
    assert items[0]["content"] == "find the auth bug"
    assert items[1]["role"] == "assistant"
    assert items[1]["content"] == "looking at handlers.py"


def test_peek_projects_tool_call_and_result_items(
    session_fixture: _Fixture,
) -> None:
    """History exposes tool calls and results in their original order."""
    stored = session_fixture.conv_store.append(
        session_fixture.child_conv_id,
        [
            NewConversationItem(
                type="function_call",
                response_id="resp_tool_call",
                data=FunctionCallData(
                    agent="researcher",
                    name="sys_os_shell",
                    arguments='{"command":"pwd"}',
                    call_id="call_pwd",
                ),
            ),
            NewConversationItem(
                type="function_call_output",
                response_id="resp_tool_call",
                data=FunctionCallOutputData(
                    call_id="call_pwd",
                    output="/workspace/project",
                ),
            ),
        ],
    )

    payload = json.loads(
        SysSessionGetHistoryTool().invoke(
            json.dumps(
                {
                    "conversation_id": session_fixture.child_conv_id,
                    "tail_items": 2,
                }
            ),
            session_fixture.ctx,
        )
    )

    assert payload["items"] == [
        {
            "role": "assistant",
            "type": "tool_call",
            "name": "sys_os_shell",
            "args": '{"command":"pwd"}',
            "id": stored[0].id,
            "created_at": stored[0].created_at,
        },
        {
            "role": "tool",
            "type": "tool_result",
            "name": None,
            "content": "/workspace/project",
            "id": stored[1].id,
            "created_at": stored[1].created_at,
        },
    ]


def test_peek_truncates_and_offsets_tool_call_fields(
    session_fixture: _Fixture,
) -> None:
    """Tool-call arguments and results obey the same paging window as text."""
    session_fixture.conv_store.append(
        session_fixture.child_conv_id,
        [
            NewConversationItem(
                type="function_call",
                response_id="resp_tool_window",
                data=FunctionCallData(
                    agent="researcher",
                    name="search",
                    arguments="abcdefghijklmno",
                    call_id="call_search",
                ),
            ),
            NewConversationItem(
                type="function_call_output",
                response_id="resp_tool_window",
                data=FunctionCallOutputData(
                    call_id="call_search",
                    output="0123456789abcdef",
                ),
            ),
        ],
    )

    payload = json.loads(
        SysSessionGetHistoryTool().invoke(
            json.dumps(
                {
                    "conversation_id": session_fixture.child_conv_id,
                    "tail_items": 2,
                    "content_max_chars": 5,
                    "content_offset_chars": 3,
                }
            ),
            session_fixture.ctx,
        )
    )

    assert payload["items"][0]["args"] == "defgh [truncated]"
    assert payload["items"][1]["content"] == "34567 [truncated]"


def test_peek_joins_text_blocks_and_ignores_non_text_blocks(
    session_fixture: _Fixture,
) -> None:
    """Message projection keeps textual blocks while ignoring images/metadata."""
    stored = session_fixture.conv_store.append(
        session_fixture.child_conv_id,
        [
            NewConversationItem(
                type="message",
                response_id="resp_mixed_content",
                data=MessageData(
                    role="assistant",
                    agent="researcher",
                    content=[
                        {"type": "output_text", "text": "first"},
                        {"type": "input_image", "detail": "low"},
                        {"type": "input_text", "text": "second"},
                    ],
                ),
            )
        ],
    )

    payload = json.loads(
        SysSessionGetHistoryTool().invoke(
            json.dumps(
                {
                    "conversation_id": session_fixture.child_conv_id,
                    "tail_items": 1,
                }
            ),
            session_fixture.ctx,
        )
    )

    assert payload["items"] == [
        {
            "role": "assistant",
            "type": "text",
            "content": "first\nsecond",
            "id": stored[0].id,
            "created_at": stored[0].created_at,
        }
    ]


_HISTORY_CONTENT_SCENARIOS = [
    pytest.param(3000, 4000, "R" * 3000, id="raised-limit"),
    pytest.param(3000, None, "R" * 2000 + " [truncated]", id="default-limit"),
    # An explicit limit recovers one long item in full (a sub-agent
    # handoff longer than the inbox delivery cap stays reachable).
    pytest.param(13000, 50000, "R" * 13000, id="explicit-limit-recovers-long-item"),
    # The total prompt budget still bounds a single read.
    pytest.param(
        _HISTORY_MAX_TOTAL_CHARS + 50,
        _HISTORY_MAX_TOTAL_CHARS * 2,
        "R" * _HISTORY_MAX_TOTAL_CHARS + " [truncated]",
        id="budget-ceiling",
    ),
    # No stored item is needed because validation rejects before projection.
    pytest.param(None, 0, "content_max_chars must be >= 1", id="non-positive"),
]


@pytest.mark.parametrize(
    ("content_length", "content_max_chars", "expected"),
    _HISTORY_CONTENT_SCENARIOS,
)
def test_peek_content_limit_scenario(
    session_fixture: _Fixture,
    content_length: int | None,
    content_max_chars: int | None,
    expected: str,
) -> None:
    """Apply one history content-limit scenario through the in-process tool."""
    content = "R" * content_length if content_length is not None else None
    arguments: dict[str, object] = {"conversation_id": session_fixture.child_conv_id}
    if content is not None:
        arguments["tail_items"] = 1
    if content_max_chars is not None:
        arguments["content_max_chars"] = content_max_chars

    if content is not None:
        session_fixture.conv_store.append(
            session_fixture.child_conv_id,
            [
                NewConversationItem(
                    type="message",
                    response_id="resp_content_limit",
                    data=MessageData(
                        role="assistant",
                        content=[{"type": "output_text", "text": content}],
                        agent="researcher",
                    ),
                )
            ],
        )

    payload = json.loads(
        SysSessionGetHistoryTool().invoke(json.dumps(arguments), session_fixture.ctx)
    )
    actual = payload["error"] if "error" in payload else payload["items"][0]["content"]
    assert actual == expected


def _append_assistant_text(session_fixture: _Fixture, text: str) -> None:
    """Persist one assistant message with ``text`` on the child conversation."""
    session_fixture.conv_store.append(
        session_fixture.child_conv_id,
        [
            NewConversationItem(
                type="message",
                response_id="resp_offset_paging",
                data=MessageData(
                    role="assistant",
                    content=[{"type": "output_text", "text": text}],
                    agent="researcher",
                ),
            )
        ],
    )


def _peek_last_content(
    session_fixture: _Fixture,
    *,
    content_max_chars: int,
    content_offset_chars: int,
) -> str:
    """Read the child's last item content through the in-process tool."""
    payload = json.loads(
        SysSessionGetHistoryTool().invoke(
            json.dumps(
                {
                    "conversation_id": session_fixture.child_conv_id,
                    "tail_items": 1,
                    "content_max_chars": content_max_chars,
                    "content_offset_chars": content_offset_chars,
                }
            ),
            session_fixture.ctx,
        )
    )
    if "error" in payload:
        return str(payload["error"])
    return str(payload["items"][0]["content"])


def test_peek_offset_pages_through_long_item(session_fixture: _Fixture) -> None:
    """
    Stepping ``content_offset_chars`` by the window size reconstructs a
    content field longer than one window — the tail of a long sub-agent
    handoff is reachable, not permanently cut off.
    """
    text = "BEGIN|" + ("0123456789" * 2000) + "|END"
    _append_assistant_text(session_fixture, text)

    window = 12000
    first = _peek_last_content(session_fixture, content_max_chars=window, content_offset_chars=0)
    second = _peek_last_content(
        session_fixture, content_max_chars=window, content_offset_chars=window
    )

    assert first == text[:window] + " [truncated]"
    # The second window reaches the true end: no marker, tail present.
    assert second == text[window:]
    assert second.endswith("|END")
    assert first.removesuffix(" [truncated]") + second == text


def test_peek_offset_window_ending_at_text_end_has_no_marker(
    session_fixture: _Fixture,
) -> None:
    """A window that ends exactly at the end of the content adds no marker."""
    _append_assistant_text(session_fixture, "A" * 200 + "B" * 100)
    content = _peek_last_content(session_fixture, content_max_chars=100, content_offset_chars=200)
    assert content == "B" * 100


def test_peek_offset_past_end_returns_empty_content(session_fixture: _Fixture) -> None:
    """An offset at or past the end of the content yields an empty field."""
    _append_assistant_text(session_fixture, "short text")
    content = _peek_last_content(session_fixture, content_max_chars=100, content_offset_chars=5000)
    assert content == ""


@pytest.mark.parametrize(
    ("raw_offset", "expected_error"),
    [
        pytest.param(-1, "content_offset_chars must be >= 0", id="negative"),
        pytest.param(True, "content_offset_chars must be a whole number, got True", id="boolean"),
        pytest.param(1.5, "content_offset_chars must be a whole number, got 1.5", id="fractional"),
        pytest.param(
            "abc", "content_offset_chars must be a whole number, got 'abc'", id="non-numeric"
        ),
    ],
)
def test_peek_rejects_invalid_offset(
    session_fixture: _Fixture,
    raw_offset: object,
    expected_error: str,
) -> None:
    """Invalid offsets are rejected with a model-readable error."""
    raw = SysSessionGetHistoryTool().invoke(
        json.dumps(
            {
                "conversation_id": session_fixture.child_conv_id,
                "content_offset_chars": raw_offset,
            }
        ),
        session_fixture.ctx,
    )
    assert json.loads(raw)["error"] == expected_error


# These coercion cases cover the helper imported by the runner REST dispatcher.
# The runner suite repeats only the four path-level scenarios, not these cases.


def test_peek_rejects_boolean_content_limit(session_fixture: _Fixture) -> None:
    """Boolean content limits do not pass as integers."""
    raw = SysSessionGetHistoryTool().invoke(
        json.dumps(
            {
                "conversation_id": session_fixture.child_conv_id,
                "content_max_chars": True,
            }
        ),
        session_fixture.ctx,
    )

    assert json.loads(raw)["error"] == "content_max_chars must be a whole number, got True"


def test_peek_rejects_fractional_float_content_limit(session_fixture: _Fixture) -> None:
    """Fractional float content limits are rejected instead of truncated."""
    raw = SysSessionGetHistoryTool().invoke(
        json.dumps(
            {
                "conversation_id": session_fixture.child_conv_id,
                "content_max_chars": 1.5,
            }
        ),
        session_fixture.ctx,
    )

    assert json.loads(raw)["error"] == "content_max_chars must be a whole number, got 1.5"


def test_peek_accepts_integral_float_content_limit(session_fixture: _Fixture) -> None:
    """An integral float applies its exact effective content limit."""
    content = "abcdefghij"
    session_fixture.conv_store.append(
        session_fixture.child_conv_id,
        [
            NewConversationItem(
                type="message",
                response_id="resp_integral_float_limit",
                data=MessageData(
                    role="assistant",
                    content=[{"type": "output_text", "text": content}],
                    agent="researcher",
                ),
            )
        ],
    )

    raw = SysSessionGetHistoryTool().invoke(
        json.dumps(
            {
                "conversation_id": session_fixture.child_conv_id,
                "tail_items": 1,
                "content_max_chars": 5.0,
            }
        ),
        session_fixture.ctx,
    )

    assert json.loads(raw)["items"][0]["content"] == "abcde [truncated]"


def test_peek_combined_limits_preserve_total_prompt_bound(session_fixture: _Fixture) -> None:
    """The per-item override scales down when a large tail is requested."""
    long_review = "R" * 3000
    session_fixture.conv_store.append(
        session_fixture.child_conv_id,
        [
            NewConversationItem(
                type="message",
                response_id="resp_bounded_review",
                data=MessageData(
                    role="assistant",
                    content=[{"type": "output_text", "text": long_review}],
                    agent="researcher",
                ),
            )
        ],
    )

    raw = SysSessionGetHistoryTool().invoke(
        json.dumps(
            {
                "conversation_id": session_fixture.child_conv_id,
                "tail_items": _HISTORY_MAX_TAIL,
                "content_max_chars": 12000,
            }
        ),
        session_fixture.ctx,
    )
    content = json.loads(raw)["items"][-1]["content"]
    assert content == long_review[:2000] + " [truncated]"


def test_peek_surfaces_pending_elicitation_after_stored_items(
    session_fixture: _Fixture,
) -> None:
    """
    A sub-agent parked on an elicitation surfaces in peek output.

    The elicitation never lands in the conversation store (it lives
    only in the pending-elicitations index), so before this fix a
    peek on a sub-agent blocked on ``AskUserQuestion`` ended at the
    last stored message with no sign it needed input — the exact bug
    this fix addresses. Peek must append the index's outstanding prompt after
    the two stored messages.
    """
    pending_elicitations.record_publish(
        session_fixture.child_conv_id,
        {
            "type": "response.elicitation_request",
            "elicitation_id": "elicit_bio",
            "params": {
                "mode": "form",
                "message": "Answer 3 questions on human biology",
                "requestedSchema": {"properties": {"q1": {}, "q2": {}, "q3": {}}},
            },
        },
    )

    tool = SysSessionGetHistoryTool()
    raw = tool.invoke(
        json.dumps({"conversation_id": session_fixture.child_conv_id}),
        session_fixture.ctx,
    )
    items = json.loads(raw)["items"]

    # 3 = 2 stored messages + 1 synthesized pending elicitation. If 2,
    # the index isn't being read; the parent stays blind to the prompt.
    assert len(items) == 3
    # The elicitation is the most recent act, so it's appended last —
    # after the user/assistant messages, in chronological order.
    elicit = items[-1]
    assert elicit["type"] == "pending_elicitation"
    assert elicit["elicitation_id"] == "elicit_bio"
    # The prompt text proves the params payload traversed the index →
    # snapshot → projector path, not just a bare "blocked" sentinel.
    assert elicit["prompt"] == "Answer 3 questions on human biology"
    assert elicit["fields"] == ["q1", "q2", "q3"]
    # The stored messages still precede it and are unchanged.
    assert items[0]["role"] == "user"
    assert items[1]["role"] == "assistant"


def test_peek_no_pending_elicitation_when_index_empty(
    session_fixture: _Fixture,
) -> None:
    """
    With nothing parked, peek returns only the stored items.

    Guards the inverse of the surfacing test: peek must not invent a
    pending_elicitation item when the index is empty for the target.
    """
    tool = SysSessionGetHistoryTool()
    raw = tool.invoke(
        json.dumps({"conversation_id": session_fixture.child_conv_id}),
        session_fixture.ctx,
    )
    items = json.loads(raw)["items"]
    # Exactly the two fixture messages — no synthesized elicitation.
    assert len(items) == 2
    assert all(item["type"] != "pending_elicitation" for item in items)


def test_peek_default_tail_when_omitted(session_fixture: _Fixture) -> None:
    """
    Omitting ``tail_items`` falls back to ``_HISTORY_DEFAULT_TAIL``.

    The fixture has two items, fewer than the default. A regression
    that used 0 or 1 as the fallback would clip output. The
    assertion uses ``len(items) == 2`` because the fixture only
    inserted two — anything less means the default was wrong.
    """
    assert _HISTORY_DEFAULT_TAIL >= 2, (
        "Test depends on the default exceeding the fixture's item count "
        "so omitting tail_items returns everything."
    )
    tool = SysSessionGetHistoryTool()
    raw = tool.invoke(
        json.dumps({"conversation_id": session_fixture.child_conv_id}),
        session_fixture.ctx,
    )
    items = json.loads(raw)["items"]
    assert len(items) == 2


def test_peek_clamps_oversize_tail_items(session_fixture: _Fixture) -> None:
    """
    ``tail_items`` exceeding ``_HISTORY_MAX_TAIL`` is clamped to the
    cap, not rejected.

    The schema's ``maximum`` bound is advisory (LLM providers
    don't all enforce schema validation), so the handler clamps
    explicitly. A regression that dropped the clamp would let a
    misbehaving caller request thousands of items and balloon
    prompt size.

    To genuinely exercise the clamp, this test extends the
    fixture's child conversation with enough extra items that
    the post-clamp list_items request is the limiting factor
    (not the data set size). Specifically: ``_HISTORY_MAX_TAIL + 10``
    extra items, totaling ``_HISTORY_MAX_TAIL + 12`` items in the
    child. Calling peek with ``tail_items = _HISTORY_MAX_TAIL * 20``
    must return exactly ``_HISTORY_MAX_TAIL`` items — proving the
    clamp engaged. Without the clamp the LLM would receive all
    ``_HISTORY_MAX_TAIL + 12`` items.
    """
    extra_count = _HISTORY_MAX_TAIL + 10
    session_fixture.conv_store.append(
        session_fixture.child_conv_id,
        [
            NewConversationItem(
                type="message",
                response_id="resp_test_clamp",
                data=MessageData(
                    role="assistant",
                    content=[{"type": "output_text", "text": f"item {i}"}],
                    agent="researcher",
                ),
            )
            for i in range(extra_count)
        ],
    )

    tool = SysSessionGetHistoryTool()
    raw = tool.invoke(
        json.dumps(
            {
                "conversation_id": session_fixture.child_conv_id,
                "tail_items": _HISTORY_MAX_TAIL * 20,
            },
        ),
        session_fixture.ctx,
    )
    payload = json.loads(raw)
    assert "error" not in payload
    # Exactly the cap. Without the clamp this would be the full
    # _HISTORY_MAX_TAIL + 12 items (= 2 fixture seeds + extras);
    # without the extras seeded above this would be 2 regardless
    # of the clamp. The exact equality is the only assertion shape
    # that catches BOTH a missing clamp and a clamp set to the
    # wrong constant.
    assert len(payload["items"]) == _HISTORY_MAX_TAIL


def test_peek_rejects_non_integer_tail_items(session_fixture: _Fixture) -> None:
    """
    Non-integer ``tail_items`` returns a validation error (not a
    crash).

    A regression that passed the raw value through to ``int()``
    would raise (which the framework would surface as
    ``[llm] (error with no details)``); the handler must catch
    the conversion failure and return an actionable error to the
    LLM.
    """
    tool = SysSessionGetHistoryTool()
    raw = tool.invoke(
        json.dumps(
            {
                "conversation_id": session_fixture.child_conv_id,
                "tail_items": "many",
            }
        ),
        session_fixture.ctx,
    )
    payload = json.loads(raw)
    assert "error" in payload
    assert "tail_items" in payload["error"]


def test_peek_unknown_conversation_id_returns_not_found(
    session_fixture: _Fixture,
) -> None:
    """
    Peek for a ``conversation_id`` that doesn't exist returns
    ``session_not_found``.

    A pre-fix regression where the lookup matched the wrong row
    (e.g. by partial id) would surface here as a successful peek
    against the existing fixture child rather than a not-found.
    """
    tool = SysSessionGetHistoryTool()
    raw = tool.invoke(
        json.dumps({"conversation_id": "1d0b12236c77f69f5073a53583de1a3f"}),
        session_fixture.ctx,
    )
    payload = json.loads(raw)
    assert payload["error"] == "session_not_found"
    assert payload["conversation_id"] == "1d0b12236c77f69f5073a53583de1a3f"


def test_peek_out_of_tree_conversation_is_rejected(
    session_fixture: _Fixture,
) -> None:
    """
    Peek refuses a conversation_id from a different spawn tree.

    The caller's tree is identified by ``root_conversation_id``;
    a child of an unrelated parent has a different root and must
    be rejected with ``session_out_of_tree``. Without this guard,
    any agent could read any other agent's conversation by
    guessing/leaking conversation_ids.
    """
    # Build a totally separate tree: a different parent conversation
    # and a child under it. The child's root_conversation_id is its
    # parent's id, which differs from the fixture's parent_conv_id.
    other_parent = session_fixture.conv_store.create_conversation(kind="default")
    other_child = session_fixture.conv_store.create_conversation(
        kind="sub_agent",
        title="other:secret",
        parent_conversation_id=other_parent.id,
    )

    tool = SysSessionGetHistoryTool()
    raw = tool.invoke(
        json.dumps({"conversation_id": other_child.id}),
        session_fixture.ctx,
    )
    payload = json.loads(raw)
    assert payload["error"] == "session_out_of_tree"
    assert payload["conversation_id"] == other_child.id


def test_peek_top_level_conversation_in_tree_is_rejected(
    session_fixture: _Fixture,
) -> None:
    """
    Peek refuses a top-level conversation_id even when it's in the
    caller's spawn tree.

    The caller's own root conversation passes the tree-membership
    check (its ``root_conversation_id`` equals the caller's
    ``root_id``) but it isn't a sub-agent — its title doesn't
    follow the ``"<agent>:<title>"`` convention. The tool must
    return ``session_not_a_sub_agent`` rather than letting
    ``_agent_title_from_conversation`` raise.

    :param session_fixture: Per-test fixture providing the tool ctx
        and parent conversation id.
    """
    tool = SysSessionGetHistoryTool()
    raw = tool.invoke(
        json.dumps({"conversation_id": session_fixture.parent_conv_id}),
        session_fixture.ctx,
    )
    payload = json.loads(raw)
    assert payload["error"] == "session_not_a_sub_agent"
    assert payload["conversation_id"] == session_fixture.parent_conv_id


def test_close_top_level_conversation_in_tree_is_rejected(
    session_fixture: _Fixture,
) -> None:
    """
    Close refuses a top-level conversation_id even when it's in
    the caller's spawn tree.

    Same invariant as the peek case — the LLM cannot tombstone a
    non-sub-agent conversation, so the tool returns
    ``session_not_a_sub_agent`` and leaves the row's title intact.

    :param session_fixture: Per-test fixture providing the tool ctx
        and parent conversation id.
    """
    tool = SysSessionCloseTool()
    raw = tool.invoke(
        json.dumps({"conversation_id": session_fixture.parent_conv_id}),
        session_fixture.ctx,
    )
    payload = json.loads(raw)
    assert payload["error"] == "session_not_a_sub_agent"
    assert payload["conversation_id"] == session_fixture.parent_conv_id

    parent_after = session_fixture.conv_store.get_conversation(
        session_fixture.parent_conv_id,
    )
    assert parent_after is not None
    assert _CLOSED_TITLE_INFIX not in (parent_after.title or "")


# ── Close invoke tests ────────────────────────────────────


@pytest.mark.parametrize(
    ("stored_title", "bare_title"),
    [
        pytest.param("researcher:auth", "auth", id="plain-title"),
        pytest.param("researcher:my :closed: notes", "my :closed: notes", id="closed-text-title"),
    ],
)
def test_close_marks_closed_and_tombstones_internal_title(
    session_fixture: _Fixture, stored_title: str, bare_title: str
) -> None:
    """
    Close marks the child closed and internally tombstones its title.

    The explicit ``omnigent.closed=true`` label is the behavioral
    marker write paths consume. The conv_id title suffix still
    guarantees uniqueness against the partial unique index on
    ``(parent_conversation_id, title)`` even if the same logical
    session is closed multiple times across the parent's lifetime.
    A regression that omitted the suffix would let two closes collide
    on the index. A title that merely contains ``:closed:`` text is
    kept whole; only the row's own suffix is appended.
    """
    session_fixture.conv_store.update_conversation(
        session_fixture.child_conv_id, title=stored_title
    )
    tool = SysSessionCloseTool()
    raw = tool.invoke(
        json.dumps({"conversation_id": session_fixture.child_conv_id}),
        session_fixture.ctx,
    )
    payload = json.loads(raw)
    assert payload == {
        "closed": True,
        "conversation_id": session_fixture.child_conv_id,
        "agent": "researcher",
        "title": bare_title,
    }

    # Inspect the underlying row directly via list_conversations —
    # exercises the same lookup path the next spawn would use.
    children = session_fixture.conv_store.list_conversations(
        kind="sub_agent",
        parent_conversation_id=session_fixture.parent_conv_id,
        limit=100,
    )
    titles = [c.title for c in children.data]
    expected = f"{stored_title}{_CLOSED_TITLE_INFIX}{session_fixture.child_conv_id}"
    assert expected in titles, (
        f"expected title {expected!r} in {titles!r} — close did not "
        "rewrite the child's title with the conv_id suffix."
    )
    # And the bare title is gone — proves a follow-up spawn would
    # find no match.
    assert stored_title not in titles


def test_close_then_peek_by_id_still_resolves_tombstoned_row(
    session_fixture: _Fixture,
) -> None:
    """
    After close, peek by conversation_id still resolves the row but
    its title is now tombstoned. Peek by the original
    ``(agent, title)`` lookup (used by send / list) would no
    longer find it.

    The tombstone is non-destructive: peek still works against
    the now-tombstoned conversation_id (the tombstone only
    affects title-based lookups). What we verify here is that
    the title rewrite landed and the result still references the
    same conversation_id, and that the agent/title fields are
    recovered correctly from the tombstoned title.
    """
    SysSessionCloseTool().invoke(
        json.dumps({"conversation_id": session_fixture.child_conv_id}),
        session_fixture.ctx,
    )
    # The conversation_id remains valid; peek by id still works.
    raw = SysSessionGetHistoryTool().invoke(
        json.dumps({"conversation_id": session_fixture.child_conv_id}),
        session_fixture.ctx,
    )
    payload = json.loads(raw)
    assert "error" not in payload
    # The agent/title fields come from the post-tombstone title
    # (``"researcher:auth:closed:<id>"``); the helper strips the row's
    # own ``:closed:<id>`` suffix so the bare ``"auth"`` is recovered.
    assert payload["agent"] == "researcher"
    assert payload["title"] == "auth"


def test_peek_keeps_user_title_text_containing_closed_infix(
    session_fixture: _Fixture,
) -> None:
    """
    Peek must not truncate an open child's title at ``:closed:`` text.

    A user can rename any session, so ``:closed:`` may appear inside a
    title as ordinary text. Only the row's own ``:closed:<id>`` suffix
    is the internal tombstone; anything else must round-trip verbatim.
    """
    session_fixture.conv_store.update_conversation(
        session_fixture.child_conv_id, title="researcher:my :closed: notes"
    )
    raw = SysSessionGetHistoryTool().invoke(
        json.dumps({"conversation_id": session_fixture.child_conv_id}),
        session_fixture.ctx,
    )
    payload = json.loads(raw)
    assert "error" not in payload
    assert payload["agent"] == "researcher"
    assert payload["title"] == "my :closed: notes"


@pytest.mark.parametrize(
    "spell_id",
    [
        pytest.param(lambda row_id: f"conv_{row_id}", id="pre-migration-conv-prefix"),
        pytest.param(str.upper, id="uppercase"),
    ],
)
def test_peek_strips_a_tombstone_written_in_another_spelling_of_the_rows_id(
    session_fixture: _Fixture, spell_id: Callable[[str], str]
) -> None:
    """Older closes wrote ``:closed:conv_<hex>``; peek must still recover the bare title.

    :param spell_id: How the older close spelled this row's id in the marker.
    """
    row_id = session_fixture.child_conv_id
    session_fixture.conv_store.update_conversation(
        row_id, title=f"researcher:auth:closed:{spell_id(row_id)}"
    )
    raw = SysSessionGetHistoryTool().invoke(
        json.dumps({"conversation_id": row_id}),
        session_fixture.ctx,
    )
    payload = json.loads(raw)
    assert "error" not in payload
    assert payload["agent"] == "researcher"
    assert payload["title"] == "auth"


def test_history_and_close_preserve_colon_rich_titles(
    session_fixture: _Fixture,
) -> None:
    """User titles may contain colons after the agent-name separator."""
    child = session_fixture.conv_store.create_conversation(
        kind="sub_agent",
        title="researcher:auth:phase-1",
        parent_conversation_id=session_fixture.parent_conv_id,
    )

    history = json.loads(
        SysSessionGetHistoryTool().invoke(
            json.dumps({"conversation_id": child.id}),
            session_fixture.ctx,
        )
    )
    closed = json.loads(
        SysSessionCloseTool().invoke(
            json.dumps({"conversation_id": child.id}),
            session_fixture.ctx,
        )
    )
    stored = session_fixture.conv_store.get_conversation(child.id)

    assert history["agent"] == "researcher"
    assert history["title"] == "auth:phase-1"
    assert closed["agent"] == "researcher"
    assert closed["title"] == "auth:phase-1"
    assert stored is not None
    assert stored.title == f"researcher:auth:phase-1{_CLOSED_TITLE_INFIX}{child.id}"


def test_close_is_idempotent_for_a_tombstoned_child(
    session_fixture: _Fixture,
) -> None:
    """Retrying close returns the same result and does not rewrite identity."""
    tool = SysSessionCloseTool()
    first = json.loads(
        tool.invoke(
            json.dumps({"conversation_id": session_fixture.child_conv_id}),
            session_fixture.ctx,
        )
    )
    stored_after_first = session_fixture.conv_store.get_conversation(session_fixture.child_conv_id)
    second = json.loads(
        tool.invoke(
            json.dumps({"conversation_id": session_fixture.child_conv_id}),
            session_fixture.ctx,
        )
    )
    stored_after_second = session_fixture.conv_store.get_conversation(
        session_fixture.child_conv_id
    )

    assert second == first
    assert stored_after_first is not None
    assert stored_after_second is not None
    assert stored_after_second.title == stored_after_first.title
    assert stored_after_second.labels[CLOSED_LABEL_KEY] == CLOSED_LABEL_VALUE


def test_close_same_named_child_does_not_close_another_parent_tree(
    session_fixture: _Fixture,
) -> None:
    """Closing one parent's child leaves an identically named child open elsewhere."""
    other_parent = session_fixture.conv_store.create_conversation(kind="default")
    other_child = session_fixture.conv_store.create_conversation(
        kind="sub_agent",
        title="researcher:auth",
        parent_conversation_id=other_parent.id,
    )

    closed = json.loads(
        SysSessionCloseTool().invoke(
            json.dumps({"conversation_id": session_fixture.child_conv_id}),
            session_fixture.ctx,
        )
    )
    other_ctx = ToolContext(
        task_id="task_other",
        agent_id="agent_other",
        conversation_id=other_parent.id,
    )
    other_listing = json.loads(SysSessionListTool().invoke("{}", other_ctx))
    other_stored = session_fixture.conv_store.get_conversation(other_child.id)

    assert closed["closed"] is True
    assert other_listing["sub_agents"] == [
        {
            "agent": "researcher",
            "title": "auth",
            "conversation_id": other_child.id,
        }
    ]
    assert other_stored is not None
    assert other_stored.labels.get(CLOSED_LABEL_KEY) != CLOSED_LABEL_VALUE


def test_close_succeeds_regardless_of_session_state(session_fixture: _Fixture) -> None:
    """
    Close tombstones the child conversation regardless of any live
    session state.

    The tasks table has been removed and the task-based busy check
    (``_busy_check_or_none``) now always returns ``None``. Close
    proceeds unconditionally; live-session awareness is the
    responsibility of the caller.

    :param session_fixture: Pre-built fixture with a child conversation.
    """
    raw = SysSessionCloseTool().invoke(
        json.dumps({"conversation_id": session_fixture.child_conv_id}),
        session_fixture.ctx,
    )
    payload = json.loads(raw)
    assert payload.get("closed") is True
    assert payload["conversation_id"] == session_fixture.child_conv_id

    # The title is tombstoned and the closed label is set — proves
    # close ran to completion.
    children = session_fixture.conv_store.list_conversations(
        kind="sub_agent",
        parent_conversation_id=session_fixture.parent_conv_id,
        limit=100,
    )
    titles = [c.title for c in children.data]
    assert "researcher:auth" not in titles
    closed_child = session_fixture.conv_store.get_conversation(session_fixture.child_conv_id)
    assert closed_child is not None
    assert closed_child.labels[CLOSED_LABEL_KEY] == CLOSED_LABEL_VALUE


def test_session_list_skips_label_closed_child_with_original_title(
    session_fixture: _Fixture,
) -> None:
    """
    ``sys_session_list`` treats the closed label as authoritative.

    This covers the behavioral marker independently from the legacy
    title tombstone. If a row has the original human title but is
    labelled closed, it must not reappear as a resumable sub-agent;
    otherwise ``sys_session_send`` by name could keep talking to a
    session the parent explicitly closed.
    """
    session_fixture.conv_store.set_labels(
        session_fixture.child_conv_id,
        {CLOSED_LABEL_KEY: CLOSED_LABEL_VALUE},
    )

    raw = SysSessionListTool().invoke("{}", session_fixture.ctx)
    payload = json.loads(raw)
    assert payload["sub_agents"] == []


def test_session_list_returns_open_children_and_filters_non_resumable_rows(
    session_fixture: _Fixture,
) -> None:
    """Listing includes open named children but hides malformed/closed rows."""
    session_fixture.conv_store.create_conversation(
        kind="sub_agent",
        title="legacy-child",
        parent_conversation_id=session_fixture.parent_conv_id,
    )
    legacy_closed = session_fixture.conv_store.create_conversation(
        kind="sub_agent",
        title="researcher:old",
        parent_conversation_id=session_fixture.parent_conv_id,
    )
    # A legacy close tombstoned the row by appending the marker and its own id.
    session_fixture.conv_store.update_conversation(
        legacy_closed.id, title=f"researcher:old{_CLOSED_TITLE_INFIX}{legacy_closed.id}"
    )
    labelled_closed = session_fixture.conv_store.create_conversation(
        kind="sub_agent",
        title="researcher:labelled",
        parent_conversation_id=session_fixture.parent_conv_id,
    )
    session_fixture.conv_store.set_labels(
        labelled_closed.id,
        {CLOSED_LABEL_KEY: CLOSED_LABEL_VALUE},
    )

    payload = json.loads(SysSessionListTool().invoke("{}", session_fixture.ctx))

    assert payload == {
        "sub_agents": [
            {
                "agent": "researcher",
                "title": "auth",
                "conversation_id": session_fixture.child_conv_id,
            }
        ],
        "sessions": [],
    }


def test_session_list_is_scoped_to_the_calling_parent(
    session_fixture: _Fixture,
) -> None:
    """A same-named child under another parent never leaks into the list."""
    other_parent = session_fixture.conv_store.create_conversation(kind="default")
    other_child = session_fixture.conv_store.create_conversation(
        kind="sub_agent",
        title="researcher:auth",
        parent_conversation_id=other_parent.id,
    )

    own_payload = json.loads(SysSessionListTool().invoke("{}", session_fixture.ctx))
    other_ctx = ToolContext(
        task_id="task_other",
        agent_id="agent_other",
        conversation_id=other_parent.id,
    )
    other_payload = json.loads(SysSessionListTool().invoke("{}", other_ctx))

    assert [row["conversation_id"] for row in own_payload["sub_agents"]] == [
        session_fixture.child_conv_id
    ]
    assert [row["conversation_id"] for row in other_payload["sub_agents"]] == [other_child.id]


def test_session_list_schema_exposes_bounded_pagination() -> None:
    """The harness can discover the same pagination inputs the runner accepts."""

    properties = SysSessionListTool().get_schema()["function"]["parameters"]["properties"]

    assert "default" not in properties["limit"]
    assert properties["limit"]["maximum"] == 100
    assert properties["cursor"]["type"] == "string"
    # Trigger-template managers pass it to find workers they archived.
    assert properties["include_archived"]["type"] == "boolean"
    # Own sessions by default; other users' shared sessions only on request.
    assert properties["visibility"]["enum"] == ["mine", "shared", "all"]


def test_close_unknown_conversation_id_returns_not_found(
    session_fixture: _Fixture,
) -> None:
    """
    Close with an unknown ``conversation_id`` returns
    ``session_not_found`` (no DB mutation).
    """
    raw = SysSessionCloseTool().invoke(
        json.dumps({"conversation_id": "761ec01d1fb0a45d2e3159d0d47a5e70"}),
        session_fixture.ctx,
    )
    payload = json.loads(raw)
    assert payload["error"] == "session_not_found"
    assert payload["conversation_id"] == "761ec01d1fb0a45d2e3159d0d47a5e70"


def test_close_out_of_tree_conversation_is_rejected(
    session_fixture: _Fixture,
) -> None:
    """
    Close refuses a conversation_id from a different spawn tree
    (``session_out_of_tree``) and leaves the row's title intact.

    Without the tree-scope check, any agent could tombstone any
    other agent's session by guessing conversation_ids. The
    regression we care about is silent acceptance — the row
    should remain unchanged on the way out.
    """
    other_parent = session_fixture.conv_store.create_conversation(kind="default")
    other_child = session_fixture.conv_store.create_conversation(
        kind="sub_agent",
        title="other:secret",
        parent_conversation_id=other_parent.id,
    )

    raw = SysSessionCloseTool().invoke(
        json.dumps({"conversation_id": other_child.id}),
        session_fixture.ctx,
    )
    payload = json.loads(raw)
    assert payload["error"] == "session_out_of_tree"
    assert payload["conversation_id"] == other_child.id

    # Verify the out-of-tree row's title was not rewritten.
    refreshed = session_fixture.conv_store.get_conversation(other_child.id)
    assert refreshed is not None
    assert refreshed.title == "other:secret"


# ── Argument-parsing edge cases ───────────────────────────


def test_peek_invalid_json_returns_error(session_fixture: _Fixture) -> None:
    """
    Malformed JSON arguments produce an error, not a crash.

    The handler runs ``json.loads`` defensively and surfaces
    parse failures as actionable errors. A regression that let the
    JSONDecodeError propagate would surface as
    ``[llm] (error with no details)``.
    """
    raw = SysSessionGetHistoryTool().invoke(
        "{not valid json",
        session_fixture.ctx,
    )
    payload = json.loads(raw)
    assert "error" in payload
    assert "invalid arguments" in payload["error"]


@pytest.mark.parametrize("raw_arguments", ["null", "[]", '"conversation"'])
def test_peek_non_object_arguments_return_structured_errors(
    session_fixture: _Fixture,
    raw_arguments: str,
) -> None:
    """JSON values other than objects must not escape the tool boundary."""
    raw = SysSessionGetHistoryTool().invoke(raw_arguments, session_fixture.ctx)
    payload = json.loads(raw)

    assert "error" in payload
    assert "arguments must be a JSON object" in payload["error"]


@pytest.mark.parametrize("conversation_id", [None, 0, True, ["conv"]])
def test_peek_non_string_conversation_ids_return_structured_errors(
    session_fixture: _Fixture,
    conversation_id: object,
) -> None:
    """Provider-side schema bypasses still get an actionable ID error."""
    raw = SysSessionGetHistoryTool().invoke(
        json.dumps({"conversation_id": conversation_id}),
        session_fixture.ctx,
    )
    payload = json.loads(raw)

    assert payload["error"] == (
        "sys_session_get_history requires a non-empty 'conversation_id' string"
    )


def test_session_list_requires_a_live_caller_conversation(
    session_fixture: _Fixture,
) -> None:
    """A list call outside a workflow fails loudly instead of broadening scope."""
    ctx_without_session = ToolContext(
        task_id=session_fixture.ctx.task_id,
        agent_id=session_fixture.ctx.agent_id,
    )

    with pytest.raises(RuntimeError, match="spawn tools require a conversation_id"):
        SysSessionListTool().invoke("{}", ctx_without_session)


def test_close_missing_required_field_returns_error(session_fixture: _Fixture) -> None:
    """
    Missing ``conversation_id`` argument returns a structured
    error naming the missing field.

    The error message must name the field so the LLM can correct
    and retry. A regression that returned a generic message would
    force the LLM to guess.
    """
    raw = SysSessionCloseTool().invoke(
        json.dumps({}),
        session_fixture.ctx,
    )
    payload = json.loads(raw)
    assert "error" in payload
    assert "conversation_id" in payload["error"]


def test_peek_empty_conversation_id_returns_error(session_fixture: _Fixture) -> None:
    """
    Empty-string ``conversation_id`` is rejected with an error
    (not silently treated as missing).

    A regression that fell through to ``get_conversation("")``
    would issue a useless DB query and return ``session_not_found``;
    surfacing the validation up front gives the LLM a clearer
    correction signal.
    """
    raw = SysSessionGetHistoryTool().invoke(
        json.dumps({"conversation_id": ""}),
        session_fixture.ctx,
    )
    payload = json.loads(raw)
    assert "error" in payload
    assert "conversation_id" in payload["error"]


# Tree-scoping resolution via the parent task is exercised by
# ``test_peek_returns_items_chronological`` (happy path) and
# ``test_peek_out_of_tree_conversation_is_rejected`` (rejection
# path). No standalone resolver test — the mechanism has no
# observable behavior beyond those two outcomes.
