"""Arguments and tool schema for runner-local pull request waits."""

from __future__ import annotations

from typing import Annotated, Any, Literal, get_args

from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, ValidationError

from omnigent.runner.session_prs import PullRequestRef
from omnigent.tools.base import Tool
from omnigent.tools.builtins.watch import MAX_WATCH_NOTE_CHARS

WaitEvent = Literal[
    "checks_failed",
    "checks_passed",
    "approved",
    "changes_requested",
    "conflict",
    "commented",
    "merged",
    "closed",
]
TERMINAL_EVENTS = ("merged", "closed")
_DEFAULT_EVENTS = tuple(event for event in get_args(WaitEvent) if event != "commented")


def _reference(url: object) -> PullRequestRef:
    if not isinstance(url, str):
        raise ValueError("expected a pull request URL")
    return PullRequestRef.from_url(url)


def _seconds(default: int, minimum: int, maximum: int, label: str) -> Any:
    return Field(
        default,
        ge=minimum,
        le=maximum,
        strict=True,
        description=f"{label} in seconds ({minimum} to {maximum}; default {default}).",
    )


class WaitConfig(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    pull_request: Annotated[
        PullRequestRef,
        BeforeValidator(_reference, json_schema_input_type=str),
        Field(description="The pull request URL to follow."),
    ]
    wake_on: tuple[WaitEvent, ...] = Field(
        default=_DEFAULT_EVENTS,
        description=(
            "Events that wake you. checks_failed: a check failed or was cancelled; "
            "checks_passed: every check is green on two reads in a row; approved, "
            "changes_requested: the review decision; conflict: it no longer merges cleanly; "
            "commented: someone other than its author commented or left a comment-only "
            "review. Default: all except commented. merged and closed always wake you and "
            "end the wait."
        ),
    )
    repeat: bool = Field(
        False, strict=True, description="Keep following after a wake (default false)."
    )
    interval_seconds: float = _seconds(300, 60, 3600, "Time between reads")
    deadline_seconds: float = _seconds(86400, 60, 604800, "Time until expiry")
    note: str | None = Field(
        None,
        max_length=MAX_WATCH_NOTE_CHARS,
        description="Optional note echoed in each wake (at most 1024 characters).",
    )

    @property
    def events(self) -> tuple[str, ...]:
        return tuple(dict.fromkeys((*self.wake_on, *TERMINAL_EVENTS)))


def validate_wait_set_args(args: dict[str, Any]) -> WaitConfig | str:
    try:
        return WaitConfig.model_validate(args)
    except ValidationError as exc:
        error = exc.errors(include_input=False)[0]
        return f"{error['loc'][0]}: {error['msg']}"


_PARAMETERS = WaitConfig.model_json_schema()


class SysWaitSetTool(Tool):
    @classmethod
    def name(cls) -> str:
        return "sys_wait_set"

    @classmethod
    def description(cls) -> str:
        return (
            "Wait for a pull request without polling or sleeping: you are woken when its "
            "checks fail or pass, a review decision or merge conflict arrives, or it merges "
            "or closes. Use it after you open or update a pull request you are responsible "
            "for. Returns at once with the current state; when status is 'waiting', end your "
            "turn. repeat=true keeps following it until it merges or closes. Cancel with "
            "sys_watch_cancel. The wait is lost if the runner restarts; when deadline_saved "
            "is true the server still wakes you soon after the deadline, otherwise also set "
            "a sys_timer_set timer for one you can't afford to lose."
        )

    def get_schema(self) -> dict[str, Any]:
        return {
            "type": "function",
            "function": {
                "name": self.name(),
                "description": self.description(),
                "parameters": _PARAMETERS,
            },
        }
