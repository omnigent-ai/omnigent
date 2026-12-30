"""Admission limits shared by saved inputs and the native pending-input index."""

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, cast

from omnigent.entities.conversation import InputClass
from omnigent.errors import ErrorCode, OmnigentError

PERSON_CAP = 20
PEOPLE_CAP = 100
AGENT_CAP = 50


def input_class(data: Mapping[str, Any]) -> InputClass:
    """Read the server stamp, falling back to derivation for older saved inputs."""
    options = data.get("startup_options") or {}
    if (sender_class := options.get("sender_class")) in ("person", "agent", "automatic"):
        return cast(InputClass, sender_class)
    if (
        (data.get("origin") and data.get("origin") != "session_message")
        or options.get("automatic")
        or options.get("scheduled_run")
        or options.get("factory_delivery")
        or data.get("is_meta")
        or data.get("role") == "assistant"
    ):
        return "automatic"
    if data.get("origin") == "session_message":
        return "agent"
    if not (data.get("user_authored") or options.get("user_authored")):
        return "automatic"
    if options and not options.get("user_authored"):
        return "agent"
    return "person"


@dataclass
class WaitingInputs:
    """A breakdown of the same bounded, visible inputs used by queue admission."""

    total: int = 0
    people: int = 0
    agents: int = 0
    by_sender: dict[str | None, int] = field(default_factory=dict)
    stable_ids: set[str] = field(default_factory=set)

    def add(self, sender_class: InputClass, sender: str | None) -> None:
        self.total += 1
        if sender_class == "person":
            self.people += 1
            self.by_sender[sender] = self.by_sender.get(sender, 0) + 1
        elif sender_class == "agent":
            self.agents += 1

    def check_room(
        self, sender_class: InputClass, sender: str | None, *, busy: bool = False
    ) -> None:
        refusal: tuple[int, int, str] | None = None
        if sender_class == "person":
            mine = self.by_sender.get(sender, 0)
            if mine >= PERSON_CAP:
                refusal = mine, PERSON_CAP, "you"
            elif self.people >= PEOPLE_CAP:
                refusal = self.people, PEOPLE_CAP, "people"
        elif sender_class == "agent" and self.agents >= AGENT_CAP:
            refusal = self.agents, AGENT_CAP, "other agents"
        if refusal is not None:
            count, cap, source = refusal
            advice = (
                "Wait, or stop its current turn."
                if busy
                else "Wait for it to take them, then send again."
            )
            raise OmnigentError(
                f"{count} messages from {source} are already waiting. {advice}",
                code=ErrorCode.CONFLICT,
                fields={"queue_limit": cap, "queued": count},
            )

    def include(self, other: "WaitingInputs") -> None:
        self.total += other.total
        self.people += other.people
        self.agents += other.agents
        for sender, count in other.by_sender.items():
            self.by_sender[sender] = self.by_sender.get(sender, 0) + count
        self.stable_ids.update(other.stable_ids)
