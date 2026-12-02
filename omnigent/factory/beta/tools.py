"""The beta features' tools, served to Factory sessions through one provider.

A feature adds its tools to :data:`TOOLS`. The runtime registers
:class:`BetaToolProvider` once, and only when some feature listed a tool, so a
server without beta tools offers sessions none. A tool runs on a worker thread in
the caller's context, only while the session's project is a Factory project. A
store refusal comes back as a tool error and is never retried: a cap names its
limit, and a rate limit says when to try again.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from omnigent.db.account_authority import current_account_user
from omnigent.factory.beta.mandates import propose_tool
from omnigent.factory.beta.store import BetaCapError, BetaRateLimitError, BetaStoreError
from omnigent.server.auth import LEVEL_EDIT, LEVEL_READ

if TYPE_CHECKING:
    from fastapi import Request

    from omnigent.entities import Conversation, Project
    from omnigent.factory.runtime import FactoryRuntime


@dataclass(frozen=True)
class BetaToolCall:
    """One call of a beta tool.

    :param runtime: The server's Factory runtime.
    :param conversation: The calling session.
    :param project: Its project, a Factory project.
    :param arguments: The tool's arguments.
    :param actor: The caller policies see (``{"run_as": ...}``), when known.
    """

    runtime: FactoryRuntime
    conversation: Conversation
    project: Project
    arguments: dict[str, Any]
    actor: dict[str, str] | None


@dataclass(frozen=True)
class BetaTool:
    """A beta tool.

    :param description: What it does, as sessions see it.
    :param input_schema: Its arguments' JSON schema.
    :param run: Runs a call and returns its output text.
    """

    description: str
    input_schema: dict[str, Any]
    run: Callable[[BetaToolCall], str]
    min_level: int = LEVEL_READ


#: Beta tools by the name sessions call them by.
TOOLS: dict[str, BetaTool] = {
    "mandate_propose": BetaTool(
        "Propose a replacement project mandate for a person to review and accept. "
        "Needs Editor access.",
        {
            "type": "object",
            "properties": {"text": {"type": "string"}},
            "required": ["text"],
            "additionalProperties": False,
        },
        propose_tool,
        min_level=LEVEL_EDIT,
    ),
}


def _result(text: str, *, error: bool = False) -> dict[str, Any]:
    return {"result": {"output": text}, "isError": error}


class BetaToolProvider:
    """The one Factory tool provider for every beta tool."""

    def __init__(self, runtime: FactoryRuntime) -> None:
        self._runtime = runtime

    def tools(self) -> list[dict[str, Any]]:
        return [
            {"name": name, "description": tool.description, "inputSchema": tool.input_schema}
            for name, tool in TOOLS.items()
        ]

    async def call(
        self,
        conversation: Conversation,
        name: str,
        arguments: dict[str, Any],
        actor: dict[str, str] | None,
        *,
        request: Request | None = None,
    ) -> dict[str, Any]:
        del request  # Beta tools use the verified actor and do not issue session requests.
        tool = TOOLS.get(name)
        if tool is None:
            return _result(f"Unknown Factory tool {name!r}", error=True)
        return await asyncio.to_thread(self._run, tool, conversation, arguments, actor)

    def _run(
        self,
        tool: BetaTool,
        conversation: Conversation,
        arguments: dict[str, Any],
        actor: dict[str, str] | None,
    ) -> dict[str, Any]:
        runtime = self._runtime
        project_id = conversation.project_id
        project = None
        user_id = actor.get("run_as") if actor is not None else current_account_user()
        if project_id is not None and runtime.enabled_for(user_id) and runtime.beta_ready():
            project = runtime.project(project_id)
        if project is None or not runtime.project_active(project):
            return _result("Factory is off for this session's project", error=True)
        level = runtime.project_level(project, user_id)
        if level is None or level < tool.min_level:
            return _result("You need more access to the project for this tool", error=True)
        try:
            output = tool.run(BetaToolCall(runtime, conversation, project, arguments, actor))
        except BetaCapError as exc:
            return _result(
                f"Refused: {exc}. Retrying won't help until some are removed.", error=True
            )
        except BetaRateLimitError as exc:
            seconds = exc.retry_after_seconds
            return _result(f"Refused: {exc}. Try again in {seconds}s at the earliest.", error=True)
        except BetaStoreError as exc:
            return _result(f"Refused: {exc}", error=True)
        return _result(output)
