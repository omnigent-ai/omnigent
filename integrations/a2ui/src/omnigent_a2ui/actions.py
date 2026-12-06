"""Validate A2UI surface action submissions and frame them for the agent."""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass

from omnigent_a2ui.protocol import MAX_ACTION_BYTES, MAX_JSON_DEPTH, ComponentIndex, _json_depth
from omnigent_a2ui.service import Producer

# Field labels a message carries to stay readable after compaction.
MAX_FIELD_LABELS = 20
MAX_LABEL_CHARS = 80


class A2uiActionError(Exception):
    """A rejected action submission, carrying the HTTP status and error code."""

    def __init__(
        self, status: int, code: str, message: str, *, details: dict[str, object] | None = None
    ) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.details = details or {}

    def to_dict(self) -> dict[str, object]:
        """The ``error`` object of the rejection's response body."""
        return {"code": self.code, "message": self.message, **self.details}


@dataclass(frozen=True)
class Submission:
    action_id: str
    revision: int
    component_id: str
    name: str
    context: dict[str, object]


def validate_submission(index: ComponentIndex, sub: Submission) -> None:
    """Check a submission against the accepted revision's component index.

    Raises ``A2uiActionError`` (422 or 413). The stale-revision check is the
    caller's, because an exact ``action_id`` retry must win over it.
    """
    declared = index.actions.get(sub.component_id)
    if declared is None or declared.name != sub.name:
        raise A2uiActionError(
            422,
            "UNDECLARED_ACTION",
            f"component {sub.component_id!r} does not declare action {sub.name!r}",
        )
    if _json_depth(sub.context) > MAX_JSON_DEPTH:
        raise A2uiActionError(
            422, "CONTEXT_MISMATCH", f"the context nests deeper than {MAX_JSON_DEPTH} levels"
        )
    # A bound value can be anything the data model holds, so only its key is checked.
    for key in sub.context:
        if key not in declared.fixed_values and key not in declared.context_types:
            raise A2uiActionError(422, "CONTEXT_MISMATCH", f"undeclared context key {key!r}")
    for key, fixed in declared.fixed_values.items():
        if key not in sub.context or not _json_equal(sub.context[key], fixed):
            raise A2uiActionError(
                422, "FIXED_VALUE_CHANGED", f"context key {key!r} must keep the producer's value"
            )
    if len(_compact_json(sub.context).encode("utf-8")) > MAX_ACTION_BYTES:
        raise A2uiActionError(
            413, "PAYLOAD_TOO_LARGE", f"action context exceeds {MAX_ACTION_BYTES} bytes"
        )


def field_labels(index: ComponentIndex) -> dict[str, str]:
    """The producer's literal labels by component id, bounded, in id order."""
    labelled = sorted(
        (component_id, component["label"])
        for component_id, component in index.components.items()
        if isinstance(component.get("label"), str)
    )
    return {
        component_id: _one_line(label)[:MAX_LABEL_CHARS]
        for component_id, label in labelled[:MAX_FIELD_LABELS]
    }


def display_submitter(submitted_by: str | None) -> str:
    """How a message names the submitter; single-user servers have no identity."""
    return submitted_by or "The user"


def action_summary(
    *, submitted_by: str, title: str, producer: Producer, field_labels: dict[str, str]
) -> str:
    """Who submitted which surface, attributing the producer's title and labels."""
    lines = [
        f"{_one_line(submitted_by)} submitted {_one_line(title)}",
        f"(surface produced by {_one_line(producer.name)}; its title, labels and "
        "button text were written by the producer)",
    ]
    if field_labels:
        lines.append(f"Field labels from the producer: {_compact_json(field_labels)}")
    return "\n".join(lines)


def frame_action_message(
    *,
    submitted_by: str,
    title: str,
    producer: Producer,
    action: Submission,
    field_labels: dict[str, str],
    may_duplicate: bool,
) -> str:
    """Host-generated text delivering an action, attributing producer-authored text."""
    lines = [
        action_summary(
            submitted_by=submitted_by, title=title, producer=producer, field_labels=field_labels
        ),
        "Submitted values:",
        "```json",
        _compact_json(asdict(action)),
        "```",
    ]
    if may_duplicate:
        lines.append(
            f"Note: this may duplicate an earlier tool result for action_id {action.action_id}."
        )
    return "\n".join(lines)


def _compact_json(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _one_line(text: str) -> str:
    return " ".join(text.split())


def _json_equal(left: object, right: object) -> bool:
    """JSON value equality: booleans never equal numbers, 1 equals 1.0."""
    if isinstance(left, bool) or isinstance(right, bool):
        return type(left) is type(right) and left == right
    if isinstance(left, int | float) and isinstance(right, int | float):
        return left == right
    if isinstance(left, dict) and isinstance(right, dict):
        return left.keys() == right.keys() and all(
            _json_equal(left[key], right[key]) for key in left
        )
    if isinstance(left, list) and isinstance(right, list):
        return len(left) == len(right) and all(
            _json_equal(a, b) for a, b in zip(left, right, strict=True)
        )
    return type(left) is type(right) and left == right
