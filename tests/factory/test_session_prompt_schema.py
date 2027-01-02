"""Guard router question kinds and bounded schema validation."""

import pytest

from omnigent.factory.session_prompts import _schema_validation_is_bounded, prompt_answer_kind


def _deep_schema():
    schema = {}
    for _ in range(17):
        schema = {"items": schema}
    return schema


@pytest.mark.parametrize(
    "schema,content",
    [
        ({"unused": [None] * 2048}, {}),
        (_deep_schema(), {}),
        ({"anyOf": [{}] * 65}, {}),
        ({"description": "x" * 65537}, {}),
        (
            {
                "properties": {
                    "value": {"type": "array", "items": {"enum": [str(i) for i in range(32)]}}
                }
            },
            {"value": ["31"] * 1024},
        ),
    ],
    ids=["nodes", "depth", "branches", "text", "enum-work"],
)
def test_schema_budget_rejects_unbounded_work(schema, content):
    """Individually small enums must not multiply into unbounded validation work."""
    assert not _schema_validation_is_bounded(schema, content)


def test_schema_budget_allows_a_bounded_multiselect():
    """Repeated legitimate choices remain usable within the cumulative comparison budget."""
    schema = {"properties": {"value": {"type": "array", "items": {"enum": ["first", "last"]}}}}
    assert _schema_validation_is_bounded(schema, {"value": ["last"] * 128})


@pytest.mark.parametrize(
    "question_kind",
    [
        {"phase": "pre_tool_use", "tool_name": "AskUserQuestion"},
        {"phase": "pre_tool_use", "policy_name": "cursor_native_permission"},
        {"phase": "pre_tool_use", "policy_name": "opencode_native_question"},
        {"phase": "pre_tool_use", "policy_name": "devin_native_ask_question"},
        {"phase": "codex_request_user_input"},
        {"phase": "agy_ask_question"},
        *(
            {"phase": "pi_extension_ui", "pi_extension_ui": {"method": method}}
            for method in ("input", "editor")
        ),
    ],
    ids=[
        "claude",
        "cursor",
        "opencode",
        "devin",
        "codex",
        "agy",
        "pi-input",
        "pi-editor",
    ],
)
def test_plain_question_allowlist(question_kind):
    """Shared question content cannot make an unknown producer answerable."""
    params = {"mode": "form", "ask_user_question": {"questions": []}, **question_kind}
    assert prompt_answer_kind(params) == "question"
    assert prompt_answer_kind({**params, "phase": "future_question"}) == "unsupported"
    for approval_kind in ("plan_implementation", "future_approval", None):
        assert (
            prompt_answer_kind({**params, "_meta": {"codex_approval_kind": approval_kind}})
            == "unsupported"
        )


@pytest.mark.parametrize(
    "phase",
    [
        None,
        "workflow_request_input",
        "mcp_elicitation",
        "codex_mcp_elicitation",
        "pre_tool_use",
        "tool_call",
        "tool_result",
        "request",
        "llm_request",
        "llm_response",
        "codex_command_approval",
        "codex_file_change_approval",
        "codex_apply_patch_approval",
    ],
)
def test_question_shape_does_not_authorize_approvals(phase):
    """Approval and form producers stay refused even with the shared question payload."""
    assert (
        prompt_answer_kind(
            {
                "mode": "form",
                "phase": phase,
                "tool_name": "Bash",
                "ask_user_question": {"questions": []},
                "requestedSchema": {},
            }
        )
        == "unsupported"
    )
