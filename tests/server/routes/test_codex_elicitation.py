"""Tests for the Codex elicitation protocol adapters.

These are pure-function tests — no HTTP or runtime needed.
"""

from __future__ import annotations

import itertools
import json
from collections.abc import Callable, Iterator
from typing import Any

import pytest

from omnigent.errors import OmnigentError
from omnigent.server.routes._codex_elicitation import (
    _codex_apply_patch_approval_response,
    _codex_command_approval_params,
    _codex_command_approval_response,
    _codex_command_preview,
    _codex_file_change_approval_response,
    _codex_mcp_elicitation_response,
    _codex_mcp_persist_modes,
    _json_preview,
    _string_list_answer,
    parse_codex_elicitation_request,
)
from omnigent.server.schemas import ElicitationResult

# ── parse_codex_elicitation_request ──────────────────────────────────


class TestParseCodexElicitationRequest:
    """Tests for the top-level request parser."""

    def test_missing_method_raises(self) -> None:
        with pytest.raises(OmnigentError, match="non-empty method"):
            parse_codex_elicitation_request({"id": 1, "params": {}})

    def test_empty_method_raises(self) -> None:
        with pytest.raises(OmnigentError, match="non-empty method"):
            parse_codex_elicitation_request({"id": 1, "method": "", "params": {}})

    def test_non_dict_params_raises(self) -> None:
        with pytest.raises(OmnigentError, match="params must be an object"):
            parse_codex_elicitation_request(
                {"id": 1, "method": "mcpServer/elicitation/request", "params": "bad"}
            )

    def test_missing_id_raises(self) -> None:
        with pytest.raises(OmnigentError, match="string or integer id"):
            parse_codex_elicitation_request(
                {"method": "mcpServer/elicitation/request", "params": {}}
            )

    def test_unsupported_method_raises(self) -> None:
        with pytest.raises(OmnigentError, match="Unsupported"):
            parse_codex_elicitation_request({"id": 1, "method": "unknown/method", "params": {}})

    def test_valid_mcp_form_request(self) -> None:
        req = parse_codex_elicitation_request(
            {
                "id": 1,
                "method": "mcpServer/elicitation/request",
                "params": {
                    "mode": "form",
                    "message": "Need input",
                    "requestedSchema": {"type": "object"},
                },
            }
        )
        assert req.method == "mcpServer/elicitation/request"
        assert req.params.mode == "form"

    def test_valid_command_approval(self) -> None:
        req = parse_codex_elicitation_request(
            {
                "id": 2,
                "method": "item/commandExecution/requestApproval",
                "params": {"command": "npm test"},
            }
        )
        assert req.method == "item/commandExecution/requestApproval"


# ── Codex MCP approval persistence ───────────────────────────────────


class TestCodexMcpApprovalPersistence:
    """Tests for Codex's session and durable MCP approval choices."""

    @pytest.mark.parametrize("mode", ["session", "always"])
    def test_returns_advertised_persistence_mode(self, mode: str) -> None:
        result = ElicitationResult.model_validate({"action": "accept", "_meta": {"persist": mode}})

        response = _codex_mcp_elicitation_response(
            result,
            "mcpServer/elicitation/request",
            {
                "_meta": {
                    "codex_approval_kind": "mcp_tool_call",
                    "persist": ["session", "always"],
                }
            },
        )

        assert response == {
            "action": "accept",
            "content": None,
            "_meta": {"persist": mode},
        }

    def test_rejects_unadvertised_persistence_mode(self) -> None:
        result = ElicitationResult.model_validate(
            {"action": "accept", "_meta": {"persist": "always"}}
        )

        with pytest.raises(OmnigentError, match="was not advertised"):
            _codex_mcp_elicitation_response(
                result,
                "mcpServer/elicitation/request",
                {
                    "_meta": {
                        "codex_approval_kind": "mcp_tool_call",
                        "persist": ["session"],
                    }
                },
            )

    def test_ignores_malformed_advertised_modes(self) -> None:
        params = {
            "_meta": {
                "codex_approval_kind": "mcp_tool_call",
                "persist": ["session", {"unexpected": "object"}, None],
            }
        }

        assert _codex_mcp_persist_modes(params) == {"session"}


# ── Codex file-change approval persistence ─────────────────────────────


_FILE_CHANGE_METHOD = "item/fileChange/requestApproval"
_APPLY_PATCH_METHOD = "applyPatchApproval"


class TestCodexFileChangeApprovalPersistence:
    """Tests for Codex's session-scoped file-change approval choice."""

    @pytest.mark.parametrize("method", [_FILE_CHANGE_METHOD, _APPLY_PATCH_METHOD])
    def test_params_advertise_session_scope(self, method: str) -> None:
        req = parse_codex_elicitation_request(
            {
                "id": 21,
                "method": method,
                "params": {"threadId": "thread_1", "turnId": "turn_1", "itemId": "item_1"},
            }
        )

        assert req.params.model_dump()["codex_persist_modes"] == ["session"]

    def test_session_accept_returns_accept_for_session(self) -> None:
        result = ElicitationResult.model_validate(
            {"action": "accept", "_meta": {"persist": "session"}}
        )

        response = _codex_file_change_approval_response(result, _FILE_CHANGE_METHOD, {})

        assert response == {"decision": "acceptForSession"}

    def test_legacy_session_accept_returns_approved_for_session(self) -> None:
        result = ElicitationResult.model_validate(
            {"action": "accept", "_meta": {"persist": "session"}}
        )

        response = _codex_apply_patch_approval_response(result, _APPLY_PATCH_METHOD, {})

        assert response == {"decision": "approved_for_session"}

    @pytest.mark.parametrize(
        ("build_response", "method", "action", "decision"),
        [
            (_codex_file_change_approval_response, _FILE_CHANGE_METHOD, "accept", "accept"),
            (_codex_file_change_approval_response, _FILE_CHANGE_METHOD, "decline", "decline"),
            (_codex_file_change_approval_response, _FILE_CHANGE_METHOD, "cancel", "cancel"),
            (_codex_apply_patch_approval_response, _APPLY_PATCH_METHOD, "accept", "approved"),
            (_codex_apply_patch_approval_response, _APPLY_PATCH_METHOD, "decline", "denied"),
            (_codex_apply_patch_approval_response, _APPLY_PATCH_METHOD, "cancel", "abort"),
        ],
    )
    def test_one_time_verdicts_keep_plain_decisions(
        self,
        build_response: Callable[[ElicitationResult, str, dict[str, Any]], dict[str, Any]],
        method: str,
        action: str,
        decision: str,
    ) -> None:
        result = ElicitationResult.model_validate({"action": action})

        assert build_response(result, method, {}) == {"decision": decision}

    @pytest.mark.parametrize(
        ("build_response", "method", "decline", "accept"),
        [
            (_codex_file_change_approval_response, _FILE_CHANGE_METHOD, "decline", "accept"),
            (_codex_apply_patch_approval_response, _APPLY_PATCH_METHOD, "denied", "approved"),
        ],
    )
    def test_non_session_verdicts_ignore_persistence_meta(
        self,
        build_response: Callable[[ElicitationResult, str, dict[str, Any]], dict[str, Any]],
        method: str,
        decline: str,
        accept: str,
    ) -> None:
        declined = ElicitationResult.model_validate(
            {"action": "decline", "_meta": {"persist": "session"}}
        )
        unadvertised = ElicitationResult.model_validate(
            {"action": "accept", "_meta": {"persist": "always"}}
        )

        assert build_response(declined, method, {}) == {"decision": decline}
        assert build_response(unadvertised, method, {}) == {"decision": accept}


# ── Codex MCP tool approval asked as requestUserInput ─────────────────


_APPROVAL_QUESTION_ID = "mcp_tool_call_approval_call_1"
_APPROVAL_QUESTION = 'Allow the omnigent MCP server to run tool "sys_read_inbox"?'
_ALLOW_OPTION = {"label": "Allow", "description": "Run the tool and continue."}
_SESSION_OPTION = {
    "label": "Allow for this session",
    "description": "Run the tool and remember this choice for this session.",
}
_ALWAYS_OPTION = {
    "label": "Allow and don't ask me again",
    "description": "Run the tool and remember this choice for future tool calls.",
}
_CANCEL_OPTION = {"label": "Cancel", "description": "Cancel this tool call."}


def _request_user_input(questions: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "id": 0,
        "method": "item/tool/requestUserInput",
        "params": {
            "threadId": "thread_1",
            "turnId": "turn_1",
            "itemId": "call_1",
            "questions": questions,
        },
    }


def _approval_question(options: list[dict[str, str]]) -> dict[str, Any]:
    return {
        "id": _APPROVAL_QUESTION_ID,
        "header": "Approve app tool call?",
        "question": _APPROVAL_QUESTION,
        "isOther": False,
        "isSecret": False,
        "options": options,
    }


class TestCodexMcpToolApprovalQuestion:
    """Tests for Codex's question-shaped MCP tool approval."""

    @pytest.mark.parametrize(
        ("options", "persist_modes"),
        [
            ([_ALLOW_OPTION, _SESSION_OPTION, _CANCEL_OPTION], ["session"]),
            (
                [_ALLOW_OPTION, _SESSION_OPTION, _ALWAYS_OPTION, _CANCEL_OPTION],
                ["session", "always"],
            ),
            ([_ALLOW_OPTION, _CANCEL_OPTION], []),
        ],
        ids=["session", "session-and-always", "one-time-only"],
    )
    def test_params_render_an_approval_card_with_offered_scopes(
        self, options: list[dict[str, str]], persist_modes: list[str]
    ) -> None:
        req = parse_codex_elicitation_request(_request_user_input([_approval_question(options)]))

        params = req.params.model_dump()
        assert "ask_user_question" not in params
        assert params["message"] == _APPROVAL_QUESTION
        assert params["policy_name"] == "codex_native_mcp_tool_approval"
        assert params["codex_persist_modes"] == persist_modes
        assert params["item_id"] == "call_1"

    @pytest.mark.parametrize(
        "questions",
        [
            [_approval_question([{"label": "Yes"}, {"label": "No"}])],
            [
                _approval_question([_ALLOW_OPTION, _CANCEL_OPTION]),
                {"id": "q2", "question": "Why?"},
            ],
            [{**_approval_question([_ALLOW_OPTION, _CANCEL_OPTION]), "id": "framework"}],
        ],
        ids=["no-allow-option", "several-questions", "other-question-id"],
    )
    def test_other_questions_keep_the_question_form(self, questions: list[dict[str, Any]]) -> None:
        req = parse_codex_elicitation_request(_request_user_input(questions))

        params = req.params.model_dump()
        assert params["message"] == "Codex needs input"
        assert "codex_persist_modes" not in params
        assert params["ask_user_question"]["questions"][0]["question"] == _APPROVAL_QUESTION

    @pytest.mark.parametrize(
        ("verdict", "answers"),
        [
            ({"action": "accept"}, ["Allow"]),
            ({"action": "accept", "_meta": {"persist": "session"}}, ["Allow for this session"]),
            (
                {"action": "accept", "_meta": {"persist": "always"}},
                ["Allow and don't ask me again"],
            ),
        ],
        ids=["once", "session", "always"],
    )
    def test_accept_answers_with_the_matching_option(
        self, verdict: dict[str, Any], answers: list[str]
    ) -> None:
        req = parse_codex_elicitation_request(
            _request_user_input(
                [
                    _approval_question(
                        [_ALLOW_OPTION, _SESSION_OPTION, _ALWAYS_OPTION, _CANCEL_OPTION]
                    )
                ]
            )
        )

        response = req.build_response(ElicitationResult.model_validate(verdict))

        assert response == {"answers": {_APPROVAL_QUESTION_ID: {"answers": answers}}}

    def test_unoffered_scope_stays_one_time(self) -> None:
        req = parse_codex_elicitation_request(
            _request_user_input([_approval_question([_ALLOW_OPTION, _SESSION_OPTION])])
        )
        result = ElicitationResult.model_validate(
            {"action": "accept", "_meta": {"persist": "always"}}
        )

        assert req.build_response(result) == {
            "answers": {_APPROVAL_QUESTION_ID: {"answers": ["Allow"]}}
        }

    @pytest.mark.parametrize("action", ["decline", "cancel"])
    def test_rejection_sends_no_allow_answer(self, action: str) -> None:
        req = parse_codex_elicitation_request(
            _request_user_input([_approval_question([_ALLOW_OPTION, _SESSION_OPTION])])
        )
        result = ElicitationResult.model_validate(
            {"action": action, "_meta": {"persist": "session"}}
        )

        assert req.build_response(result) == {"answers": {}}


# ── _string_list_answer ──────────────────────────────────────────────


class TestStringListAnswer:
    """Tests for answer normalization."""

    def test_string_input(self) -> None:
        assert _string_list_answer("React") == ["React"]

    def test_empty_string(self) -> None:
        assert _string_list_answer("") == []

    def test_list_input(self) -> None:
        assert _string_list_answer(["a", "b"]) == ["a", "b"]

    def test_list_with_non_strings(self) -> None:
        assert _string_list_answer(["a", 123, "b"]) == ["a", "b"]

    def test_none_input(self) -> None:
        assert _string_list_answer(None) == []

    def test_numeric_input(self) -> None:
        assert _string_list_answer(42) == ["42"]


# ── _codex_command_preview ───────────────────────────────────────────


class TestCodexCommandPreview:
    """Tests for command preview extraction."""

    def test_string_command(self) -> None:
        assert _codex_command_preview({"command": "npm test"}) == "npm test"

    def test_list_command(self) -> None:
        assert _codex_command_preview({"command": ["npm", "test"]}) == "npm test"

    def test_empty_command(self) -> None:
        assert _codex_command_preview({"command": ""}) is None

    def test_missing_command(self) -> None:
        assert _codex_command_preview({}) is None


# ── _json_preview ────────────────────────────────────────────────────


class TestJsonPreview:
    """Tests for the bounded preview function."""

    @pytest.mark.parametrize(
        "value",
        [
            {"content": 'é\n"\\' * 3000},
            list(range(5000)),
            {"a": "x" * 1020, "b": "yy"},
            {2: "a", None: "c", 1.5: "d", False: "e"},
            {"nested": {"deep": [1, 2.5, True, None, "z" * 50]}, "empty": [[], {}]},
            {"x" * 2000: 1},
        ],
    )
    def test_matches_json_dumps(self, value: object) -> None:
        assert _json_preview(value) == json.dumps(value, ensure_ascii=False)[:1024]

    def test_stops_encoding_at_the_cut(self) -> None:
        """An endless list still gets a preview, so nothing past the cut is encoded."""

        class Endless(list[str]):
            def __iter__(self) -> Iterator[str]:
                return itertools.repeat("x")

        assert _json_preview(Endless()) == ("[" + '"x", ' * 300)[:1024]

    def test_falls_back_to_repr(self) -> None:
        assert _json_preview({"a": object()}).startswith("{'a': <object object")


# ── Codex command approval persistence ──────────────────────────────

_COMMAND_METHOD = "item/commandExecution/requestApproval"
_OFFERED_RULE = [".venv/bin/python", "-m", "pytest"]


def _command_params(command: str, rule: list[str]) -> dict[str, object]:
    return {
        "command": command,
        "availableDecisions": [{"acceptWithExecpolicyAmendment": {"execpolicy_amendment": rule}}],
    }


def _fingerprint_of(params: dict[str, object]) -> str:
    value = _codex_command_approval_params(1, _COMMAND_METHOD, params).model_dump()[
        "approval_request_fingerprint"
    ]
    assert isinstance(value, str)
    return value


class TestCodexCommandApprovalPersistence:
    """The web choice selects an offered rule; the server derives it."""

    def test_offered_rule_is_exposed_to_approval_card(self) -> None:
        card = _codex_command_approval_params(
            1, _COMMAND_METHOD, _command_params("pytest -q", _OFFERED_RULE)
        ).model_dump()

        assert card["execpolicy_amendment"] == _OFFERED_RULE
        assert isinstance(card["approval_request_fingerprint"], str)

    def test_plain_accept_remains_one_time(self) -> None:
        params = _command_params("pytest -q", _OFFERED_RULE)

        assert _codex_command_approval_response(
            ElicitationResult(action="accept"), _COMMAND_METHOD, params
        ) == {"decision": "accept"}

    def test_remember_uses_server_side_offered_rule(self) -> None:
        params = _command_params("pytest -q", _OFFERED_RULE)
        result = ElicitationResult(
            action="accept",
            content={"remember": True, "request_fingerprint": _fingerprint_of(params)},
        )

        assert _codex_command_approval_response(result, _COMMAND_METHOD, params) == {
            "decision": {"acceptWithExecpolicyAmendment": {"execpolicy_amendment": _OFFERED_RULE}}
        }

    def test_remember_requires_an_offered_rule(self) -> None:
        params: dict[str, object] = {"command": "pytest -q"}
        result = ElicitationResult(
            action="accept",
            content={"remember": True, "request_fingerprint": _fingerprint_of(params)},
        )

        with pytest.raises(OmnigentError, match="did not offer a persistent rule"):
            _codex_command_approval_response(result, _COMMAND_METHOD, params)

    @pytest.mark.parametrize(
        "available_decisions",
        [
            "acceptWithExecpolicyAmendment",
            {"acceptWithExecpolicyAmendment": {"execpolicy_amendment": _OFFERED_RULE}},
            [],
            [None],
            ["acceptWithExecpolicyAmendment"],
            [{"acceptWithExecpolicyAmendment": "python -m pytest"}],
            [{"acceptWithExecpolicyAmendment": {"execpolicy_amendment": "python -m pytest"}}],
            [{"acceptWithExecpolicyAmendment": {"execpolicy_amendment": {}}}],
            [{"acceptWithExecpolicyAmendment": {"execpolicy_amendment": []}}],
            [{"acceptWithExecpolicyAmendment": {"execpolicy_amendment": [None]}}],
            [{"acceptWithExecpolicyAmendment": {"execpolicy_amendment": [".venv/bin/python", 3]}}],
            [{"acceptWithExecpolicyAmendment": {"execpolicy_amendment": ["python", ""]}}],
        ],
    )
    def test_remember_rejects_malformed_offered_rule(self, available_decisions: object) -> None:
        params: dict[str, object] = {
            "command": "pytest -q",
            "availableDecisions": available_decisions,
        }
        result = ElicitationResult(
            action="accept",
            content={"remember": True, "request_fingerprint": _fingerprint_of(params)},
        )

        with pytest.raises(OmnigentError, match="did not offer a persistent rule"):
            _codex_command_approval_response(result, _COMMAND_METHOD, params)

    def test_remember_requires_displayed_fingerprint(self) -> None:
        params = _command_params("pytest -q", _OFFERED_RULE)
        result = ElicitationResult(action="accept", content={"remember": True})

        with pytest.raises(OmnigentError, match="changed"):
            _codex_command_approval_response(result, _COMMAND_METHOD, params)

    def test_reused_fingerprint_for_a_different_request_is_rejected(self) -> None:
        displayed = _fingerprint_of(_command_params("pytest -q", _OFFERED_RULE))
        later = _command_params("sh -c other", ["sh", "-c"])
        result = ElicitationResult(
            action="accept", content={"remember": True, "request_fingerprint": displayed}
        )

        with pytest.raises(OmnigentError, match="changed"):
            _codex_command_approval_response(result, _COMMAND_METHOD, later)

    @pytest.mark.parametrize("action", ["decline", "cancel"])
    def test_remember_requires_approval(self, action: str) -> None:
        params = _command_params("pytest -q", _OFFERED_RULE)
        result = ElicitationResult(
            action=action,  # type: ignore[arg-type]
            content={"remember": True, "request_fingerprint": _fingerprint_of(params)},
        )

        with pytest.raises(OmnigentError, match="Only an approval"):
            _codex_command_approval_response(result, _COMMAND_METHOD, params)

    @pytest.mark.parametrize("action", ["accept", "decline", "cancel"])
    def test_client_supplied_rule_is_rejected(self, action: str) -> None:
        result = ElicitationResult(
            action=action,  # type: ignore[arg-type]
            content={"execpolicy_amendment": _OFFERED_RULE},
        )

        with pytest.raises(OmnigentError, match="cannot supply its own execpolicy amendment"):
            _codex_command_approval_response(
                result, _COMMAND_METHOD, _command_params("pytest -q", _OFFERED_RULE)
            )

    def test_legacy_command_approval_cannot_remember(self) -> None:
        params = _command_params("pytest -q", _OFFERED_RULE)
        result = ElicitationResult(
            action="accept",
            content={"remember": True, "request_fingerprint": _fingerprint_of(params)},
        )

        with pytest.raises(OmnigentError, match="do not offer persistent rules"):
            _codex_command_approval_response(result, "execCommandApproval", params)
