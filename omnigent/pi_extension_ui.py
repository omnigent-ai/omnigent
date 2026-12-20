"""Pi extension UI elicitation adapters."""

from __future__ import annotations

from typing import Any

from omnigent.server.schemas import ElicitationRequestParams, ElicitationResult

DIALOG_METHODS: frozenset[str] = frozenset(
    {"confirm", "select", "input", "editor", "ask"}
)
FIRE_AND_FORGET_METHODS: frozenset[str] = frozenset(
    {"notify", "setStatus", "setWidget", "setTitle", "set_editor_text"}
)

POLICY_NAME = "pi_native_extension_ui"
PHASE = "pi_extension_ui"


def is_dialog_method(method: object) -> bool:
    """Return whether *method* is a Pi dialog that needs a client response."""
    return method in DIALOG_METHODS


def is_fire_and_forget_method(method: object) -> bool:
    """Return whether *method* is a Pi chrome update with no response."""
    return method in FIRE_AND_FORGET_METHODS


def timeout_seconds(req: dict[str, Any]) -> float | None:
    """Pi's optional dialog timeout (milliseconds) as seconds, or ``None``."""
    raw = req.get("timeout")
    if isinstance(raw, bool) or not isinstance(raw, int | float) or raw <= 0:
        return None
    return float(raw) / 1000.0


def to_elicitation_params(req: dict[str, Any]) -> ElicitationRequestParams:
    """Convert a Pi extension UI request into elicitation params for the web UI."""
    method = req.get("method")
    if not is_dialog_method(method):
        raise ValueError(f"Unsupported Pi extension UI method: {method!r}")

    extras: dict[str, Any] = {"pi_extension_ui": req}
    if method == "confirm":
        return ElicitationRequestParams(
            mode="form",
            message=_confirm_message(req),
            requestedSchema=None,
            url=None,
            phase=PHASE,
            policy_name=POLICY_NAME,
            **extras,
        )

    if method == "ask":
        return ElicitationRequestParams(
            mode="form",
            message=_ask_message(req),
            requestedSchema=None,
            url=None,
            phase=PHASE,
            policy_name=POLICY_NAME,
            **extras,
            ask_user_question=_ask_user_question(req, method),
        )

    extras["ask_user_question"] = _ask_user_question(req, method)
    title = _nonempty_str(req.get("title")) or "Pi needs your input"
    return ElicitationRequestParams(
        mode="form",
        message=title,
        requestedSchema=None,
        url=None,
        phase=PHASE,
        policy_name=POLICY_NAME,
        **extras,
    )


def to_ui_response(
    req: dict[str, Any],
    result: ElicitationResult | None,
) -> dict[str, Any]:
    """Convert an elicitation verdict into a Pi ``extension_ui_response``."""
    response_id = req.get("id")
    req_id = response_id if isinstance(response_id, str) and response_id else ""
    method = req.get("method")
    accepted = result is not None and result.action == "accept"
    if method == "confirm":
        return {
            "type": "extension_ui_response",
            "id": req_id,
            "confirmed": accepted,
        }
    if result is None or result.action != "accept":
        return {"type": "extension_ui_response", "id": req_id, "cancelled": True}
    if method == "ask":
        return {
            "type": "extension_ui_response",
            "id": req_id,
            "data": _ask_answer_data(req, result),
        }
    value = _accepted_text(req, result)
    labels = _select_labels(req) if method == "select" else []
    if value is None or (labels and value not in labels):
        return {"type": "extension_ui_response", "id": req_id, "cancelled": True}
    return {"type": "extension_ui_response", "id": req_id, "value": value}


def _confirm_message(req: dict[str, Any]) -> str:
    """Compose the binary-card prompt from title + message, without markdown."""
    title = _nonempty_str(req.get("title"))
    message = _nonempty_str(req.get("message"))
    if title and message:
        return f"{title}\n\n{message}"
    return title or message or "Pi needs your confirmation"


def _ask_user_question(req: dict[str, Any], method: object) -> dict[str, Any]:
    """Build an AskUserQuestion payload for select/input/editor/ask."""
    if method == "ask":
        return _ask_questions_payload(req)
    title = _nonempty_str(req.get("title")) or "Pi needs your input"
    option_labels = _select_labels(req) if method == "select" else []
    header: str | None = None
    options: list[dict[str, Any]]
    if option_labels:
        options = [{"label": label} for label in option_labels]
    elif method == "editor":
        options = []
        header = "Editor"
    else:
        # A placeholder radio could be submitted without the user typing.
        options = []
        header = _nonempty_str(req.get("placeholder")) or "Input"
    question: dict[str, Any] = {
        "id": "0",
        "question": title,
        "options": options,
        "multiSelect": False,
        # Pi ``select`` only accepts one of its supplied labels. Input,
        # editor, and an empty select still need the form's custom row.
        "isOther": not bool(option_labels),
    }
    if header:
        question["header"] = header
    if method == "editor":
        prefill = req.get("prefill")
        question["textInput"] = {"default": prefill if isinstance(prefill, str) else ""}
    return {"questions": [question]}


def _ask_message(req: dict[str, Any]) -> str:
    """Compose the ask prompt from the first question, without markdown."""
    questions = req.get("questions")
    if isinstance(questions, list):
        for question in questions:
            if isinstance(question, dict):
                text = _nonempty_str(question.get("question"))
                if text:
                    return text
    return "Omp needs your input"


def _ask_questions_payload(req: dict[str, Any]) -> dict[str, Any]:
    """Build a multi-question AskUserQuestion payload for the ``ask`` method.

    The extension normalizes omp's ``ask`` arguments into a structured list
    (``[{id, question, options: [{value}], multi}]``). Map each into the chat
    question shape; the ask contract always allows free text besides the
    options, so ``isOther`` is set.
    """
    raw_questions = req.get("questions")
    questions: list[dict[str, Any]] = []
    if isinstance(raw_questions, list):
        for position, item in enumerate(raw_questions):
            if not isinstance(item, dict):
                continue
            question_text = _nonempty_str(item.get("question")) or f"Question {position + 1}"
            question_id = _nonempty_str(item.get("id")) or str(position)
            options: list[dict[str, Any]] = []
            raw_options = item.get("options")
            if isinstance(raw_options, list):
                for opt in raw_options:
                    if isinstance(opt, dict):
                        label = _nonempty_str(opt.get("label")) or _nonempty_str(opt.get("value"))
                        if label:
                            options.append({"label": label})
                    elif isinstance(opt, str) and opt:
                        options.append({"label": opt})
            question: dict[str, Any] = {
                "id": question_id,
                "question": question_text,
                "options": options,
                "multiSelect": item.get("multi") is True,
                "isOther": True,
            }
            questions.append(question)
    return {"questions": questions}


def _ask_answer_data(req: dict[str, Any], result: ElicitationResult) -> dict[str, Any]:
    """Map an accepted ask verdict back to flat ``{question_id: value}`` data.

    The chat submits one content entry per question keyed by the question id
    (a label string, or a list of labels for multi-select). Echo each entry
    through so the extension can map it onto the ``ask`` tool's flat data.
    """
    content = result.content
    if not isinstance(content, dict):
        return {}
    data: dict[str, Any] = {}
    for key, answer in content.items():
        if not isinstance(key, str) or not key:
            continue
        labels = _answer_labels(answer)
        if not labels:
            continue
        data[key] = labels if len(labels) != 1 else labels[0]
    return data


def _select_labels(req: dict[str, Any]) -> list[str]:
    raw_options = req.get("options")
    if not isinstance(raw_options, list):
        return []
    return [opt for opt in raw_options if isinstance(opt, str) and opt]


def _accepted_text(req: dict[str, Any], result: ElicitationResult) -> str | None:
    """Read the form answer, preserving an editor's exact text."""
    content = result.content
    if not isinstance(content, dict):
        return None
    answer: object = content.get("0")
    if answer is None:
        title = _nonempty_str(req.get("title"))
        if title:
            answer = content.get(title)
    if req.get("method") == "editor" and isinstance(answer, str):
        return answer
    labels = _answer_labels(answer)
    if not labels:
        return None
    return labels[0]


def _answer_labels(answer: object) -> list[str]:
    if isinstance(answer, str):
        return [answer] if answer else []
    if isinstance(answer, list):
        return [item for item in answer if isinstance(item, str) and item]
    return []


def _nonempty_str(value: object) -> str | None:
    return value if isinstance(value, str) and value else None
