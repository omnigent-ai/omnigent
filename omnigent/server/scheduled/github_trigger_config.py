"""Decode the web editor's saved GitHub issue trigger settings."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from omnigent.server.scheduled.schedule import strip_trigger_header

_HEADER_PREFIX = "<!-- omnigent-trigger v1 "
_HEADER_SUFFIX = " -->\n"
_REPOSITORY = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]*/[A-Za-z0-9_.-]+")
_LOGIN = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?")
_UINT32_MASK = (1 << 32) - 1


class _SavedCondition(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    field: Literal["label", "author", "assignee"]
    operator: Literal["is", "is_not", "empty"]
    value: str
    name: str | None = None


class _SavedWorker(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    placement: Literal["same_host", "managed"]
    agent_id: str | None = Field(alias="agentId")
    model: str
    effort: str
    permission_mode: str | None = Field(default=None, alias="permissionMode")


class _SavedConfig(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    source: Literal["github"]
    event: Literal["issue"]
    scope: str
    scope_operator: Literal["is", "in"] | None = Field(default=None, alias="scopeOperator")
    conditions: list[_SavedCondition]
    target: str | None = None
    instructions: str
    link_back: bool = Field(alias="linkBack")
    link_back_touched: bool | None = Field(default=None, alias="linkBackTouched")
    task_session_mode: Literal["continue"] | None = Field(default=None, alias="taskSessionMode")
    worker: _SavedWorker
    fingerprint: str


@dataclass(frozen=True)
class GitHubIssueTriggerWorker:
    placement: Literal["same_host", "managed"]
    agent_id: str | None
    model: str | None
    effort: str | None
    permission_mode: str | None


@dataclass(frozen=True)
class GitHubIssueTriggerConfig:
    repositories: tuple[str, ...]
    qualifiers: tuple[str, ...]
    instructions: str
    link_back: bool
    worker: GitHubIssueTriggerWorker
    task_session_mode: Literal["new", "continue"]

    @property
    def query(self) -> str:
        return " ".join(
            (*(f"repo:{repository}" for repository in self.repositories), *self.qualifiers)
        )


def _fingerprint(config: _SavedConfig, body: str) -> str:
    """Mirror the v1 editor's cyrb53 fingerprint over canonical UTF-16 text."""
    canonical = json.dumps(
        config.model_dump(by_alias=True, exclude_unset=True, exclude={"fingerprint"}),
        ensure_ascii=False,
        separators=(",", ":"),
    )
    # JSON.stringify escapes unpaired surrogates but hashes pairs as two UTF-16 units.
    canonical = re.sub(r"[\ud800-\udfff]", lambda match: f"\\u{ord(match[0]):04x}", canonical)
    encoded = f"{canonical}\n{body}".encode("utf-16-le", errors="surrogatepass")
    first = 0xDEADBEEF
    second = 0x41C6CE57
    for offset in range(0, len(encoded), 2):
        code_unit = int.from_bytes(encoded[offset : offset + 2], "little")
        first = ((first ^ code_unit) * 2654435761) & _UINT32_MASK
        second = ((second ^ code_unit) * 1597334677) & _UINT32_MASK
    first = (
        ((first ^ (first >> 16)) * 2246822507) ^ ((second ^ (second >> 13)) * 3266489909)
    ) & _UINT32_MASK
    second = (
        ((second ^ (second >> 16)) * 2246822507) ^ ((first ^ (first >> 13)) * 3266489909)
    ) & _UINT32_MASK
    return f"{((second & 0x1FFFFF) << 32) | first:014x}"


def _condition_qualifier(condition: _SavedCondition) -> str | None:
    if condition.operator == "empty":
        return "no:assignee" if condition.field == "assignee" else None
    value = condition.value.strip()
    if condition.field == "label":
        if not value or "\\" in value or any(ord(character) < 32 for character in value):
            return None
        if '"' in value or any(character.isspace() for character in value):
            value = '"' + value.replace('"', "") + '"'
        if value == '""':
            return None
    else:
        value = value.removeprefix("@")
        # Relative identities use the monitor's login, which can differ from the server's.
        if not _LOGIN.fullmatch(value) or value.lower() == "me":
            return None
    negate = "-" if condition.operator == "is_not" else ""
    return f"{negate}{condition.field}:{value}"


def parse_github_issue_trigger(prompt: str) -> GitHubIssueTriggerConfig | None:
    """Read supported, unmodified GitHub issue triggers and leave other prompts to the monitor."""
    if not prompt.startswith(_HEADER_PREFIX):
        return None
    body = strip_trigger_header(prompt)
    if not body.startswith("This automation watches GitHub and starts one Omnigent session"):
        return None
    header = prompt[: len(prompt) - len(body)]
    try:
        config = _SavedConfig.model_validate_json(
            header.removeprefix(_HEADER_PREFIX).removesuffix(_HEADER_SUFFIX)
        )
    except ValidationError:
        return None
    if config.fingerprint != _fingerprint(config, body):
        return None

    repositories = tuple(entry for value in config.scope.split(",") if (entry := value.strip()))
    if not repositories or any(
        not _REPOSITORY.fullmatch(repository) or repository.partition("/")[2] in {".", ".."}
        for repository in repositories
    ):
        return None
    qualifiers = ["is:issue"]
    for condition in config.conditions:
        qualifier = _condition_qualifier(condition)
        if qualifier is None:
            return None
        qualifiers.append(qualifier)
    worker = config.worker
    return GitHubIssueTriggerConfig(
        repositories=repositories,
        qualifiers=tuple(qualifiers),
        instructions=config.instructions,
        link_back=config.link_back,
        worker=GitHubIssueTriggerWorker(
            placement=worker.placement,
            agent_id=worker.agent_id or None,
            model=worker.model or None,
            effort=worker.effort or None,
            permission_mode=worker.permission_mode or None,
        ),
        task_session_mode=config.task_session_mode or "new",
    )
