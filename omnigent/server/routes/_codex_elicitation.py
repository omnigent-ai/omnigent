"""Codex app-server elicitation protocol adapters for session routes."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from typing import Any, cast

from omnigent.errors import ErrorCode, OmnigentError
from omnigent.harnesses.codex_native.elicitation import is_codex_request_id
from omnigent.server.schemas import ElicitationRequestParams, ElicitationResult

_CODEX_MCP_ELICITATION_REQUEST_METHOD = "mcpServer/elicitation/request"
_CODEX_TOOL_REQUEST_USER_INPUT_METHOD = "item/tool/requestUserInput"
_CODEX_COMMAND_EXECUTION_REQUEST_APPROVAL_METHOD = "item/commandExecution/requestApproval"
_CODEX_FILE_CHANGE_REQUEST_APPROVAL_METHOD = "item/fileChange/requestApproval"
_CODEX_PERMISSIONS_REQUEST_APPROVAL_METHOD = "item/permissions/requestApproval"
_CODEX_EXEC_COMMAND_APPROVAL_METHOD = "execCommandApproval"
_CODEX_APPLY_PATCH_APPROVAL_METHOD = "applyPatchApproval"
# Command approval params, besides ``kind``, that change what approving grants or where the
# command runs, so the whole call shown for approval must include them.
_CODEX_COMMAND_APPROVAL_CONTEXT_PARAMS = (
    "networkApprovalContext",
    "additionalPermissions",
    "environmentId",
)

# Codex always accepts a session-scoped file-change approval
# (``acceptForSession`` / ``approved_for_session``); its own TUI offers
# "Yes, and don't ask again for these files".
_CODEX_FILE_CHANGE_PERSIST_MODES: tuple[str, ...] = ("session",)

# With MCP elicitation disabled, Codex asks MCP tool approvals as a
# ``requestUserInput`` question and matches these option labels exactly.
_CODEX_MCP_TOOL_APPROVAL_QUESTION_PREFIX = "mcp_tool_call_approval"
_CODEX_MCP_TOOL_APPROVAL_ALLOW = "Allow"
_CODEX_MCP_TOOL_APPROVAL_PERSIST_LABELS: dict[str, str] = {
    "session": "Allow for this session",
    "always": "Allow and don't ask me again",
}

_CodexParamsBuilder = Callable[[Any, str, dict[str, Any]], ElicitationRequestParams]
_CodexResponseBuilder = Callable[[ElicitationResult, str, dict[str, Any]], dict[str, Any]]


@dataclass(frozen=True)
class _CodexElicitationAdapter:
    """
    Bidirectional adapter for one Codex app-server request method.

    :param build_params: Converts Codex JSON-RPC params into AP
        elicitation params, e.g. ``_codex_mcp_elicitation_params``.
    :param build_response: Converts an Omnigent web verdict into Codex's
        method-specific JSON-RPC result payload, e.g.
        ``_codex_mcp_elicitation_response``.
    """

    build_params: _CodexParamsBuilder
    build_response: _CodexResponseBuilder


@dataclass(frozen=True)
class CodexElicitationRequest:
    """
    Validated Codex request expressed in Omnigent elicitation terms.

    :param params: AP/MCP-shaped elicitation params for the web UI.
    :param method: Codex JSON-RPC method, e.g.
        ``"item/tool/requestUserInput"``.
    :param request_id: Codex JSON-RPC request id, e.g. ``12``.
    :param codex_params: Original Codex JSON-RPC params object.
    :param response_builder: Method-specific web-verdict adapter.
    """

    params: ElicitationRequestParams
    method: str
    request_id: int | str
    codex_params: dict[str, Any]
    response_builder: _CodexResponseBuilder

    def build_response(self, result: ElicitationResult) -> dict[str, Any]:
        """
        Convert a web verdict into this request's Codex response body.

        :param result: Web-submitted elicitation result.
        :returns: Codex JSON-RPC ``result`` payload.
        """
        return self.response_builder(result, self.method, self.codex_params)

    @property
    def is_blocking(self) -> bool:
        """
        Return whether this request holds up its turn until answered.

        :returns: ``False`` only when the request sets ``isBlocking: false``.
        """
        return self.codex_params.get("isBlocking") is not False

    @property
    def interrupts_on_decline(self) -> bool:
        """
        Return whether declining this request should interrupt Codex.

        A non-blocking question, such as one from ``request_user_input_async``,
        does not hold up its turn, so declining it only dismisses the card.

        :returns: ``False`` when the request sets ``isBlocking: false``.
        """
        return self.is_blocking


def parse_codex_elicitation_request(payload: dict[str, Any]) -> CodexElicitationRequest:
    """
    Validate a Codex request envelope and build its Omnigent adapter object.

    :param payload: Codex JSON-RPC request envelope, e.g.
        ``{"id": 1, "method": "mcpServer/elicitation/request",
        "params": {...}}``.
    :returns: Validated request metadata plus Omnigent elicitation params.
    :raises OmnigentError: If the request shape is unsupported or
        missing required fields.
    """
    method = payload.get("method")
    params = payload.get("params")
    request_id: object = payload.get("id")
    if not isinstance(method, str) or not method:
        raise OmnigentError(
            "Codex elicitation request must include a non-empty method string.",
            code=ErrorCode.INVALID_INPUT,
        )
    if not isinstance(params, dict):
        raise OmnigentError(
            "Codex elicitation request params must be an object.",
            code=ErrorCode.INVALID_INPUT,
        )
    if not is_codex_request_id(request_id):
        raise OmnigentError(
            "Codex elicitation request must include a string or integer id.",
            code=ErrorCode.INVALID_INPUT,
        )
    typed_request_id = cast(int | str, request_id)
    adapter = _CODEX_ELICITATION_ADAPTERS.get(method)
    if adapter is None:
        raise OmnigentError(
            f"Unsupported Codex elicitation request method: {method!r}",
            code=ErrorCode.INVALID_INPUT,
        )
    return CodexElicitationRequest(
        params=adapter.build_params(typed_request_id, method, params),
        method=method,
        request_id=typed_request_id,
        codex_params=params,
        response_builder=adapter.build_response,
    )


def _structured_codex_request_user_input(
    params: dict[str, Any],
) -> dict[str, Any] | None:
    """
    Build a structured prompt payload from Codex ``requestUserInput``.

    The web UI already renders Claude's ``ask_user_question`` extra as
    a multi-question form. Codex's ``item/tool/requestUserInput`` uses
    the same user-facing shape (question text plus selectable options),
    but its response must be keyed by stable question id. Preserve that
    id on each question so the UI can post MCP ``content`` keyed by id.

    :param params: Codex ``item/tool/requestUserInput`` params, e.g.
        ``{"questions": [{"id": "framework", "question": "Pick",
        "options": [{"label": "React"}]}]}``.
    :returns: ``{"questions": [...]}`` on success, or ``None`` when
        no usable questions are present.
    """
    questions_raw = params.get("questions")
    if not isinstance(questions_raw, list) or not questions_raw:
        return None
    questions: list[dict[str, Any]] = []
    for entry in questions_raw:
        if not isinstance(entry, dict):
            continue
        question_id = entry.get("id")
        question_text = entry.get("question")
        if not isinstance(question_id, str) or not question_id:
            continue
        if not isinstance(question_text, str) or not question_text:
            continue
        options_raw = entry.get("options")
        options: list[dict[str, Any]] = []
        if isinstance(options_raw, list):
            for opt in options_raw:
                if not isinstance(opt, dict):
                    continue
                label = opt.get("label")
                if not isinstance(label, str) or not label:
                    continue
                option: dict[str, Any] = {"label": label}
                description = opt.get("description")
                if isinstance(description, str) and description:
                    option["description"] = description
                options.append(option)
        question: dict[str, Any] = {
            "id": question_id,
            "question": question_text,
            "options": options,
            "multiSelect": False,
        }
        header = entry.get("header")
        if isinstance(header, str) and header:
            question["header"] = header
        is_other = entry.get("isOther")
        if isinstance(is_other, bool):
            question["isOther"] = is_other
        is_secret = entry.get("isSecret")
        if isinstance(is_secret, bool):
            question["isSecret"] = is_secret
        questions.append(question)
    if not questions:
        return None
    return {"questions": questions}


def _codex_mcp_tool_approval_question(params: dict[str, Any]) -> dict[str, Any] | None:
    """
    Return the question when ``requestUserInput`` is Codex's MCP tool approval.

    :param params: Codex ``item/tool/requestUserInput`` params, e.g.
        ``{"questions": [{"id": "mcp_tool_call_approval_call_1",
        "question": "Allow the omnigent MCP server to run tool ...?",
        "options": [{"label": "Allow"}, {"label": "Cancel"}]}]}``.
    :returns: The single approval question, or ``None`` for any other
        question set.
    """
    questions = params.get("questions")
    if not isinstance(questions, list) or len(questions) != 1:
        return None
    question = questions[0]
    if not isinstance(question, dict):
        return None
    question_id = question.get("id")
    question_text = question.get("question")
    if not isinstance(question_id, str) or not question_id.startswith(
        _CODEX_MCP_TOOL_APPROVAL_QUESTION_PREFIX
    ):
        return None
    if not isinstance(question_text, str) or not question_text:
        return None
    if _CODEX_MCP_TOOL_APPROVAL_ALLOW not in _codex_question_option_labels(question):
        return None
    return question


def _codex_question_option_labels(question: dict[str, Any]) -> set[str]:
    """Return the option labels offered by one Codex ``requestUserInput`` question."""
    options = question.get("options")
    if not isinstance(options, list):
        return set()
    return {
        option["label"]
        for option in options
        if isinstance(option, dict) and isinstance(option.get("label"), str)
    }


def _codex_mcp_tool_approval_persist_modes(question: dict[str, Any]) -> list[str]:
    """Return the persistence modes an MCP tool approval question offers."""
    labels = _codex_question_option_labels(question)
    return [
        mode for mode, label in _CODEX_MCP_TOOL_APPROVAL_PERSIST_LABELS.items() if label in labels
    ]


def _codex_mcp_tool_approval_answer(
    result: ElicitationResult,
    question: dict[str, Any],
) -> dict[str, Any]:
    """
    Answer Codex's MCP tool approval question with the matching option label.

    A declined approval sends no answer, so Codex does not run the tool. An
    accept whose persistence mode the question did not offer stays one-time.

    :param result: Web-submitted approval verdict.
    :param question: Approval question from
        :func:`_codex_mcp_tool_approval_question`.
    :returns: Codex ``ToolRequestUserInputResponse`` payload.
    """
    if result.action != "accept":
        return {"answers": {}}
    label = _CODEX_MCP_TOOL_APPROVAL_ALLOW
    persist = result.meta.get("persist") if result.meta is not None else None
    if isinstance(persist, str) and persist in _codex_mcp_tool_approval_persist_modes(question):
        label = _CODEX_MCP_TOOL_APPROVAL_PERSIST_LABELS[persist]
    return {"answers": {question["id"]: {"answers": [label]}}}


def _string_list_answer(value: Any) -> list[str]:
    """
    Normalize one web-submitted answer to Codex's ``answers`` list.

    :param value: MCP ``ElicitResult.content`` value, e.g. ``"React"``
        or ``["React", "Vue"]``.
    :returns: List of string answers with empty strings removed.
    """
    if isinstance(value, str):
        return [value] if value else []
    if isinstance(value, list):
        return [entry for entry in value if isinstance(entry, str) and entry]
    if value is None:
        return []
    return [str(value)]


def _codex_request_user_input_response(
    result: ElicitationResult,
    _method: str,
    params: dict[str, Any],
) -> dict[str, Any]:
    """
    Convert a web approval result into Codex ``requestUserInput`` output.

    :param result: Web-submitted elicitation result.
    :param _method: Codex app-server method, unused because this
        response shape is unique to ``requestUserInput``.
    :param params: Original Codex ``item/tool/requestUserInput`` params.
    :returns: Codex ``ToolRequestUserInputResponse`` payload.
    """
    approval_question = _codex_mcp_tool_approval_question(params)
    if approval_question is not None:
        return _codex_mcp_tool_approval_answer(result, approval_question)
    response: dict[str, Any] = {"answers": {}}
    if result.action != "accept" or not isinstance(result.content, dict):
        return response
    questions_raw = params.get("questions")
    if not isinstance(questions_raw, list):
        return response
    answers: dict[str, dict[str, list[str]]] = {}
    for entry in questions_raw:
        if not isinstance(entry, dict):
            continue
        question_id = entry.get("id")
        question_text = entry.get("question")
        if not isinstance(question_id, str) or not question_id:
            continue
        value = result.content.get(question_id)
        if value is None and isinstance(question_text, str):
            value = result.content.get(question_text)
        normalized = _string_list_answer(value)
        if normalized:
            answers[question_id] = {"answers": normalized}
    response["answers"] = answers
    return response


def _codex_mcp_elicitation_response(
    result: ElicitationResult,
    _method: str,
    params: dict[str, Any],
) -> dict[str, Any]:
    """
    Convert a web approval result into Codex MCP elicitation output.

    :param result: Web-submitted elicitation result.
    :param _method: Codex app-server method, unused because MCP
        elicitation has one response shape.
    :param params: Original Codex request params. Its ``_meta.persist``
        declaration bounds which persistence choices the web verdict
        may return.
    :returns: Codex ``McpServerElicitationRequestResponse`` payload.
    :raises OmnigentError: If the verdict asks for a persistence mode
        the original Codex request did not advertise.
    """
    response_meta: dict[str, str] | None = None
    requested_persist = result.meta.get("persist") if result.meta is not None else None
    if result.action == "accept" and requested_persist is not None:
        advertised = _codex_mcp_persist_modes(params)
        if not isinstance(requested_persist, str) or requested_persist not in advertised:
            raise OmnigentError(
                "Codex MCP persistence choice was not advertised by the request.",
                code=ErrorCode.INVALID_INPUT,
            )
        response_meta = {"persist": requested_persist}
    return {
        "action": result.action,
        "content": result.content if result.action == "accept" else None,
        "_meta": response_meta,
    }


def _codex_mcp_persist_modes(params: dict[str, Any]) -> set[str]:
    """Return the supported persistence modes advertised by Codex."""
    meta = params.get("_meta")
    if not isinstance(meta, dict) or meta.get("codex_approval_kind") != "mcp_tool_call":
        return set()
    persist = meta.get("persist")
    values = persist if isinstance(persist, list) else [persist]
    return {value for value in values if isinstance(value, str) and value in {"session", "always"}}


def _is_session_accept(result: ElicitationResult) -> bool:
    """
    Return whether a web verdict accepts a Codex file change for the session.

    Codex file changes support only the ``session`` scope; any other
    requested mode stays a one-time accept so Codex still gets an answer.

    :param result: Web-submitted elicitation result.
    :returns: ``True`` for an accept whose ``_meta.persist`` is ``"session"``.
    """
    persist = result.meta.get("persist") if result.meta is not None else None
    return result.action == "accept" and persist == "session"


def _codex_available_execpolicy_amendment(params: dict[str, Any]) -> list[str] | None:
    """Return the command prefix in Codex's offered persistent decision."""
    available = params.get("availableDecisions")
    if not isinstance(available, list):
        return None
    for decision in available:
        if not isinstance(decision, dict):
            continue
        offered = decision.get("acceptWithExecpolicyAmendment")
        if not isinstance(offered, dict):
            continue
        amendment = offered.get("execpolicy_amendment")
        if (
            isinstance(amendment, list)
            and amendment
            and all(isinstance(entry, str) and entry for entry in amendment)
        ):
            return list(amendment)
    return None


def _codex_command_approval_fingerprint(method: str, params: dict[str, Any]) -> str:
    """Bind a remembered rule to the command request shown by the web client."""
    canonical = json.dumps(
        {"method": method, "params": params}, sort_keys=True, separators=(",", ":")
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _codex_command_approval_response(
    result: ElicitationResult,
    method: str,
    params: dict[str, Any],
) -> dict[str, Any]:
    """
    Convert a web approval result into Codex command-approval output.

    Codex has two command approval methods in the app-server schema:
    the newer v2 ``item/commandExecution/requestApproval`` expects
    ``accept`` / ``decline`` / ``cancel`` literals, while the older
    ``execCommandApproval`` expects ``approved`` / ``denied`` /
    ``abort``. The web UI speaks MCP-style ``accept`` / ``decline`` /
    ``cancel`` actions, so this function is the protocol adapter.

    :param result: Web-submitted elicitation result.
    :param method: Codex app-server request method.
    :param params: Original Codex request params, including offered decisions.
    :returns: Codex command approval response payload.
    """
    content = result.content if isinstance(result.content, dict) else {}
    if "execpolicy_amendment" in content:
        raise OmnigentError(
            "A command approval cannot supply its own execpolicy amendment.",
            code=ErrorCode.INVALID_INPUT,
        )
    remember = content.get("remember")
    if remember is not None and remember is not True:
        raise OmnigentError("Invalid command persistence choice.", code=ErrorCode.INVALID_INPUT)
    decision: str | dict[str, dict[str, list[str]]]
    if method == _CODEX_COMMAND_EXECUTION_REQUEST_APPROVAL_METHOD:
        if remember:
            if result.action != "accept":
                raise OmnigentError(
                    "Only an approval can be remembered.", code=ErrorCode.INVALID_INPUT
                )
            if content.get("request_fingerprint") != _codex_command_approval_fingerprint(
                method, params
            ):
                raise OmnigentError(
                    "This command approval changed. Refresh it before remembering a rule.",
                    code=ErrorCode.INVALID_INPUT,
                )
            amendment = _codex_available_execpolicy_amendment(params)
            if amendment is None:
                raise OmnigentError(
                    "Codex did not offer a persistent rule for this command.",
                    code=ErrorCode.INVALID_INPUT,
                )
            decision = {"acceptWithExecpolicyAmendment": {"execpolicy_amendment": amendment}}
        else:
            decision = {"accept": "accept", "decline": "decline", "cancel": "cancel"}[
                result.action
            ]
    elif method == _CODEX_EXEC_COMMAND_APPROVAL_METHOD:
        if remember:
            raise OmnigentError(
                "Legacy Codex command approvals do not offer persistent rules.",
                code=ErrorCode.INVALID_INPUT,
            )
        decision = {
            "accept": "approved",
            "decline": "denied",
            "cancel": "abort",
        }[result.action]
    else:
        raise OmnigentError(
            f"Unsupported Codex command approval method: {method!r}",
            code=ErrorCode.INVALID_INPUT,
        )
    return {"decision": decision}


def _codex_file_change_approval_response(
    result: ElicitationResult,
    _method: str,
    _params: dict[str, Any],
) -> dict[str, Any]:
    """
    Convert a web verdict into Codex file-change approval output.

    A session-scoped accept (``_meta.persist == "session"``) becomes
    ``acceptForSession`` so Codex stops prompting for later changes to
    the same files.

    :param result: Web-submitted elicitation result.
    :param _method: Codex app-server method, unused because this
        response shape is unique to file-change approvals.
    :param _params: Original Codex request params, unused because the
        response depends only on the web verdict.
    :returns: Codex ``FileChangeRequestApprovalResponse`` payload.
    """
    if _is_session_accept(result):
        return {"decision": "acceptForSession"}
    return {
        "decision": {
            "accept": "accept",
            "decline": "decline",
            "cancel": "cancel",
        }[result.action]
    }


def _codex_apply_patch_approval_response(
    result: ElicitationResult,
    _method: str,
    _params: dict[str, Any],
) -> dict[str, Any]:
    """
    Convert a web verdict into legacy Codex patch approval output.

    A session-scoped accept becomes ``approved_for_session``, the legacy
    ``ReviewDecision`` spelling of ``acceptForSession``.

    :param result: Web-submitted elicitation result.
    :param _method: Codex app-server method, unused because this
        response shape is unique to legacy patch approvals.
    :param _params: Original Codex request params, unused because the
        response depends only on the web verdict.
    :returns: Codex ``ApplyPatchApprovalResponse`` payload.
    """
    if _is_session_accept(result):
        return {"decision": "approved_for_session"}
    return {
        "decision": {
            "accept": "approved",
            "decline": "denied",
            "cancel": "abort",
        }[result.action]
    }


def _codex_permissions_approval_response(
    result: ElicitationResult,
    _method: str,
    params: dict[str, Any],
) -> dict[str, Any]:
    """
    Convert a web verdict into Codex permission-profile output.

    Codex's permission approval response has no explicit denial enum;
    a rejected web verdict returns an empty grant for the current turn.
    An accepted verdict grants exactly the requested profile, with
    ``null`` entries omitted to match the response schema's optional
    fields.

    :param result: Web-submitted elicitation result.
    :param _method: Codex app-server method, unused because this
        response shape is unique to permissions approvals.
    :param params: Original Codex permissions request params.
    :returns: Codex ``PermissionsRequestApprovalResponse`` payload.
    """
    permissions: dict[str, Any] = {}
    if result.action == "accept":
        requested = params.get("permissions")
        if isinstance(requested, dict):
            for key in ("network", "fileSystem"):
                value = requested.get(key)
                if value is not None:
                    permissions[key] = value
    return {"permissions": permissions, "scope": "turn"}


def _codex_mcp_elicitation_params(
    request_id: Any,
    method: str,
    params: dict[str, Any],
) -> ElicitationRequestParams:
    """
    Build Omnigent params for Codex ``mcpServer/elicitation/request``.

    :param request_id: Codex JSON-RPC request id, e.g. ``12``.
    :param method: Codex app-server method, e.g.
        ``"mcpServer/elicitation/request"``.
    :param params: Codex MCP elicitation params.
    :returns: AP/MCP-shaped elicitation params.
    :raises OmnigentError: If required MCP fields are malformed.
    """
    mode = params.get("mode")
    message = params.get("message")
    if mode not in {"form", "url"}:
        raise OmnigentError(
            "Codex MCP elicitation params.mode must be 'form' or 'url'.",
            code=ErrorCode.INVALID_INPUT,
        )
    if not isinstance(message, str) or not message:
        raise OmnigentError(
            "Codex MCP elicitation params.message must be a non-empty string.",
            code=ErrorCode.INVALID_INPUT,
        )
    server_name = params.get("serverName")
    thread_id = params.get("threadId")
    turn_id = params.get("turnId")
    extras: dict[str, Any] = {
        "codex_method": method,
        "codex_request_id": request_id,
    }
    if isinstance(server_name, str) and server_name:
        extras["server_name"] = server_name
    if isinstance(thread_id, str) and thread_id:
        extras["thread_id"] = thread_id
    if isinstance(turn_id, str) and turn_id:
        extras["turn_id"] = turn_id
    if "_meta" in params:
        extras["_meta"] = params.get("_meta")
    if mode == "form":
        requested_schema = params.get("requestedSchema")
        if not isinstance(requested_schema, dict):
            raise OmnigentError(
                "Codex MCP form elicitation requires object params.requestedSchema.",
                code=ErrorCode.INVALID_INPUT,
            )
        return ElicitationRequestParams(
            mode="form",
            message=message,
            requestedSchema=requested_schema,
            url=None,
            phase="codex_mcp_elicitation",
            policy_name="codex_native_mcp_elicitation",
            content_preview=_json_preview(params),
            **extras,
        )
    url = params.get("url")
    if not isinstance(url, str) or not url:
        raise OmnigentError(
            "Codex MCP URL elicitation requires non-empty params.url.",
            code=ErrorCode.INVALID_INPUT,
        )
    return ElicitationRequestParams(
        mode="url",
        message=message,
        requestedSchema=None,
        url=url,
        phase="codex_mcp_elicitation",
        policy_name="codex_native_mcp_elicitation",
        content_preview=_json_preview(params),
        **extras,
    )


def _codex_tool_request_user_input_params(
    request_id: Any,
    method: str,
    params: dict[str, Any],
) -> ElicitationRequestParams:
    """
    Build Omnigent params for Codex ``item/tool/requestUserInput``.

    Codex's MCP tool approval question becomes an approval card offering
    the persistence choices its options advertise; other questions render
    as a question form.

    :param request_id: Codex JSON-RPC request id, e.g. ``12``.
    :param method: Codex app-server method, e.g.
        ``"item/tool/requestUserInput"``.
    :param params: Codex request-user-input params.
    :returns: AP/MCP-shaped elicitation params.
    :raises OmnigentError: If no usable questions are present.
    """
    thread_id = params.get("threadId")
    turn_id = params.get("turnId")
    item_id = params.get("itemId")
    extras: dict[str, Any] = {
        "codex_method": method,
        "codex_request_id": request_id,
    }
    if isinstance(thread_id, str) and thread_id:
        extras["thread_id"] = thread_id
    if isinstance(turn_id, str) and turn_id:
        extras["turn_id"] = turn_id
    if isinstance(item_id, str) and item_id:
        extras["item_id"] = item_id
    if params.get("isBlocking") is False:
        extras["is_blocking"] = False
    approval_question = _codex_mcp_tool_approval_question(params)
    if approval_question is not None:
        extras["codex_persist_modes"] = _codex_mcp_tool_approval_persist_modes(approval_question)
        return ElicitationRequestParams(
            mode="form",
            message=approval_question["question"],
            requestedSchema=None,
            url=None,
            phase="codex_mcp_tool_approval",
            policy_name="codex_native_mcp_tool_approval",
            **extras,
        )
    ask_payload = _structured_codex_request_user_input(params)
    if ask_payload is None:
        raise OmnigentError(
            "Codex requestUserInput requires at least one usable question.",
            code=ErrorCode.INVALID_INPUT,
        )
    extras["ask_user_question"] = ask_payload
    return ElicitationRequestParams(
        mode="form",
        message="Codex needs input",
        requestedSchema=None,
        url=None,
        phase="codex_request_user_input",
        policy_name="codex_native_request_user_input",
        content_preview=_json_preview(params),
        **extras,
    )


def _codex_command_approval_params(
    request_id: Any,
    method: str,
    params: dict[str, Any],
) -> ElicitationRequestParams:
    """
    Build Omnigent params for Codex command approval requests.

    :param request_id: Codex JSON-RPC request id, e.g. ``12``.
    :param method: Codex app-server method.
    :param params: Codex command approval params.
    :returns: AP/MCP-shaped elicitation params for a binary command
        approval card.
    """
    command = _codex_command_preview(params)
    cwd = params.get("cwd")
    reason = params.get("reason")
    thread_id = params.get("threadId") or params.get("conversationId")
    turn_id = params.get("turnId")
    item_id = params.get("itemId")
    call_id = params.get("callId")
    approval_id = params.get("approvalId")
    execpolicy_amendment = (
        _codex_available_execpolicy_amendment(params)
        if method == _CODEX_COMMAND_EXECUTION_REQUEST_APPROVAL_METHOD
        else None
    )
    extras: dict[str, Any] = {
        "codex_method": method,
        "codex_request_id": request_id,
        "approval_request_fingerprint": _codex_command_approval_fingerprint(method, params),
    }
    if isinstance(command, str) and command:
        extras["command"] = command
    if isinstance(cwd, str) and cwd:
        extras["cwd"] = cwd
    if isinstance(reason, str) and reason:
        extras["reason"] = reason
    if isinstance(thread_id, str) and thread_id:
        extras["thread_id"] = thread_id
    if isinstance(turn_id, str) and turn_id:
        extras["turn_id"] = turn_id
    if isinstance(item_id, str) and item_id:
        extras["item_id"] = item_id
    if isinstance(call_id, str) and call_id:
        extras["call_id"] = call_id
    if isinstance(approval_id, str) and approval_id:
        extras["approval_id"] = approval_id
    if execpolicy_amendment is not None:
        extras["execpolicy_amendment"] = execpolicy_amendment
    tool_input = _codex_command_tool_input(params)
    if tool_input is not None:
        extras["tool_input"] = tool_input
    message = "Codex wants to run a command"
    if command:
        message = f"Codex wants to run **{command}**"
    return ElicitationRequestParams(
        mode="form",
        message=message,
        requestedSchema=None,
        url=None,
        phase="codex_command_approval",
        policy_name="codex_native_command_approval",
        content_preview=_json_preview(params),
        **extras,
    )


def _codex_file_change_approval_params(
    request_id: Any,
    method: str,
    params: dict[str, Any],
) -> ElicitationRequestParams:
    """
    Build Omnigent params for Codex file-change approval requests.

    :param request_id: Codex JSON-RPC request id, e.g. ``12``.
    :param method: Codex app-server method, e.g.
        ``"item/fileChange/requestApproval"``.
    :param params: Codex file-change approval params.
    :returns: AP/MCP-shaped elicitation params.
    """
    reason = params.get("reason")
    grant_root = params.get("grantRoot")
    thread_id = params.get("threadId")
    turn_id = params.get("turnId")
    item_id = params.get("itemId")
    extras: dict[str, Any] = {
        "codex_method": method,
        "codex_request_id": request_id,
    }
    if isinstance(reason, str) and reason:
        extras["reason"] = reason
    if isinstance(grant_root, str) and grant_root:
        extras["grant_root"] = grant_root
    if isinstance(thread_id, str) and thread_id:
        extras["thread_id"] = thread_id
    if isinstance(turn_id, str) and turn_id:
        extras["turn_id"] = turn_id
    if isinstance(item_id, str) and item_id:
        extras["item_id"] = item_id
    extras["codex_persist_modes"] = list(_CODEX_FILE_CHANGE_PERSIST_MODES)
    message = "Codex wants to modify files"
    if grant_root:
        message = f"Codex wants write access under **{grant_root}**"
    return ElicitationRequestParams(
        mode="form",
        message=message,
        requestedSchema=None,
        url=None,
        phase="codex_file_change_approval",
        policy_name="codex_native_file_change_approval",
        content_preview=_json_preview(params),
        **extras,
    )


def _codex_permissions_approval_params(
    request_id: Any,
    method: str,
    params: dict[str, Any],
) -> ElicitationRequestParams:
    """
    Build Omnigent params for Codex permission-profile approval requests.

    :param request_id: Codex JSON-RPC request id, e.g. ``12``.
    :param method: Codex app-server method, e.g.
        ``"item/permissions/requestApproval"``.
    :param params: Codex permissions approval params.
    :returns: AP/MCP-shaped elicitation params.
    """
    cwd = params.get("cwd")
    reason = params.get("reason")
    permissions = params.get("permissions")
    thread_id = params.get("threadId")
    turn_id = params.get("turnId")
    item_id = params.get("itemId")
    extras: dict[str, Any] = {
        "codex_method": method,
        "codex_request_id": request_id,
    }
    if isinstance(cwd, str) and cwd:
        extras["cwd"] = cwd
    if isinstance(reason, str) and reason:
        extras["reason"] = reason
    if isinstance(permissions, dict):
        extras["permissions"] = permissions
    if isinstance(thread_id, str) and thread_id:
        extras["thread_id"] = thread_id
    if isinstance(turn_id, str) and turn_id:
        extras["turn_id"] = turn_id
    if isinstance(item_id, str) and item_id:
        extras["item_id"] = item_id
    return ElicitationRequestParams(
        mode="form",
        message="Codex requests additional permissions",
        requestedSchema=None,
        url=None,
        phase="codex_permissions_approval",
        policy_name="codex_native_permissions_approval",
        content_preview=_json_preview(params),
        **extras,
    )


def _codex_apply_patch_approval_params(
    request_id: Any,
    method: str,
    params: dict[str, Any],
) -> ElicitationRequestParams:
    """
    Build Omnigent params for legacy Codex patch approval requests.

    :param request_id: Codex JSON-RPC request id, e.g. ``12``.
    :param method: Codex app-server method, e.g.
        ``"applyPatchApproval"``.
    :param params: Codex apply-patch approval params.
    :returns: AP/MCP-shaped elicitation params.
    """
    reason = params.get("reason")
    grant_root = params.get("grantRoot")
    thread_id = params.get("conversationId")
    call_id = params.get("callId")
    files = params.get("fileChanges")
    extras: dict[str, Any] = {
        "codex_method": method,
        "codex_request_id": request_id,
    }
    if isinstance(reason, str) and reason:
        extras["reason"] = reason
    if isinstance(grant_root, str) and grant_root:
        extras["grant_root"] = grant_root
    if isinstance(thread_id, str) and thread_id:
        extras["thread_id"] = thread_id
    if isinstance(call_id, str) and call_id:
        extras["call_id"] = call_id
    if isinstance(files, dict) and files:
        extras["files"] = sorted(str(key) for key in files)
    extras["codex_persist_modes"] = list(_CODEX_FILE_CHANGE_PERSIST_MODES)
    return ElicitationRequestParams(
        mode="form",
        message="Codex wants to apply a patch",
        requestedSchema=None,
        url=None,
        phase="codex_apply_patch_approval",
        policy_name="codex_native_apply_patch_approval",
        content_preview=_json_preview(params),
        **extras,
    )


def _codex_command_tool_input(params: dict[str, Any]) -> dict[str, Any] | None:
    """
    Describe a Codex command approval's whole call in the shape of a Claude ``Bash`` input.

    ``content_preview`` stops at 1024 characters, so without it a consumer could only show a
    long call cut off. ``kind``, ``networkApprovalContext``, ``additionalPermissions`` and
    ``environmentId`` change what an approval grants or where the command runs, so they are
    included; Codex documents a missing kind as ``command``, so it is always sent, and the
    others are sent when present. Codex's ``reason`` is the call's ``description``.

    :param params: Codex command approval params.
    :returns: e.g. ``{"command": "ls", "kind": "command"}``; ``None`` when there is no command.
    """
    command = _codex_command_preview(params)
    if command is None:
        return None
    kind = params.get("kind")
    arguments: dict[str, Any] = {
        "command": command,
        "kind": kind if isinstance(kind, str) and kind else "command",
    }
    for name in _CODEX_COMMAND_APPROVAL_CONTEXT_PARAMS:
        value = params.get(name)
        if value is not None:
            arguments[name] = value
    reason = params.get("reason")
    if reason is not None:
        arguments["description"] = reason
    return arguments


def _codex_command_preview(params: dict[str, Any]) -> str | None:
    """
    Extract a displayable command string from Codex approval params.

    :param params: Codex command approval params.
    :returns: Command string, or ``None`` when absent/malformed.
    """
    command = params.get("command")
    if isinstance(command, str) and command:
        return command
    if isinstance(command, list) and command:
        parts = [part for part in command if isinstance(part, str)]
        if parts:
            return " ".join(parts)
    return None


_JSON_PREVIEW_CHARS = 1024


def _json_preview(value: Any) -> str:
    """
    Return a bounded JSON preview for an elicitation payload.

    Encodes only what the cut keeps, so a large payload costs no more than a
    small one. The text is ``json.dumps(value, ensure_ascii=False)``'s.

    :param value: JSON-like value to preview, e.g. ``{"command": "ls"}``.
    :returns: Preview string capped at 1024 characters, or the value's
        ``repr`` when it isn't JSON.
    """
    chunks: list[str] = []
    length = 0
    try:
        for chunk in _iter_json_preview_chunks(value):
            chunks.append(chunk)
            length += len(chunk)
            if length >= _JSON_PREVIEW_CHARS:
                break
    except (TypeError, ValueError, RecursionError):
        return repr(value)[:_JSON_PREVIEW_CHARS]
    return "".join(chunks)[:_JSON_PREVIEW_CHARS]


def _iter_json_preview_chunks(value: Any) -> Iterator[str]:
    """
    Yield a value's JSON text in order, with each string cut to the preview's length.

    A cut string still fills the rest of the preview, so the preview's text
    doesn't change.

    :param value: JSON-like value, e.g. ``{"command": "ls"}``.
    :returns: The text's chunks, e.g. ``"{"``, then ``'"command"'``.
    :raises TypeError: For a value or key JSON can't encode.
    """
    if isinstance(value, str):
        yield json.dumps(value[:_JSON_PREVIEW_CHARS], ensure_ascii=False)
    elif isinstance(value, dict):
        yield "{"
        for index, (key, item) in enumerate(value.items()):
            if index:
                yield ", "
            if not isinstance(key, str):
                if key is not None and not isinstance(key, (int, float)):
                    raise TypeError(f"keys must be str, int, float, bool or None, not {key!r}")
                # JSON writes a non-string key as its scalar text, e.g. "true".
                key = json.dumps(key)
            yield json.dumps(key[:_JSON_PREVIEW_CHARS], ensure_ascii=False)
            yield ": "
            yield from _iter_json_preview_chunks(item)
        yield "}"
    elif isinstance(value, (list, tuple)):
        yield "["
        for index, item in enumerate(value):
            if index:
                yield ", "
            yield from _iter_json_preview_chunks(item)
        yield "]"
    else:
        yield json.dumps(value, ensure_ascii=False)


_CODEX_ELICITATION_ADAPTERS: dict[str, _CodexElicitationAdapter] = {
    _CODEX_MCP_ELICITATION_REQUEST_METHOD: _CodexElicitationAdapter(
        build_params=_codex_mcp_elicitation_params,
        build_response=_codex_mcp_elicitation_response,
    ),
    _CODEX_TOOL_REQUEST_USER_INPUT_METHOD: _CodexElicitationAdapter(
        build_params=_codex_tool_request_user_input_params,
        build_response=_codex_request_user_input_response,
    ),
    _CODEX_COMMAND_EXECUTION_REQUEST_APPROVAL_METHOD: _CodexElicitationAdapter(
        build_params=_codex_command_approval_params,
        build_response=_codex_command_approval_response,
    ),
    _CODEX_EXEC_COMMAND_APPROVAL_METHOD: _CodexElicitationAdapter(
        build_params=_codex_command_approval_params,
        build_response=_codex_command_approval_response,
    ),
    _CODEX_FILE_CHANGE_REQUEST_APPROVAL_METHOD: _CodexElicitationAdapter(
        build_params=_codex_file_change_approval_params,
        build_response=_codex_file_change_approval_response,
    ),
    _CODEX_PERMISSIONS_REQUEST_APPROVAL_METHOD: _CodexElicitationAdapter(
        build_params=_codex_permissions_approval_params,
        build_response=_codex_permissions_approval_response,
    ),
    _CODEX_APPLY_PATCH_APPROVAL_METHOD: _CodexElicitationAdapter(
        build_params=_codex_apply_patch_approval_params,
        build_response=_codex_apply_patch_approval_response,
    ),
}

# App-server request methods that map to an Omnigent approval card.
CODEX_ELICITATION_METHODS: frozenset[str] = frozenset(_CODEX_ELICITATION_ADAPTERS)
