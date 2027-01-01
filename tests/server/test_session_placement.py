"""Guard every caller-named session runner bind with the placement check.

Cover the check's allow, refuse, and skip behavior.
"""

from __future__ import annotations

import ast
import asyncio
from collections import Counter
from pathlib import Path

import pytest
from fastapi import HTTPException, Request

from omnigent.runtime import get_conversation_store
from omnigent.stores.conversation_store import SIDE_CHAT_LABEL_KEY, SIDE_CHAT_SOURCE_LABEL_KEY
from tests.server.helpers import create_test_agent
from tests.server.integration.test_sessions_tunnel_three_layer import _RUNNER_ID, _TunnelStack
from tests.server.integration.test_sessions_tunnel_three_layer import (
    tunnel_three_layer_stack as tunnel_three_layer_stack,
)

_CORE = "routes/sessions/routes_core.py"
_HELPERS = "routes/_sessions/helpers.py"
_ORCHESTRATION = "routes/_sessions/orchestration.py"
_WRITERS = {
    "set_runner_id",
    "replace_runner_id",
    "reassign_runner_with_host",
    "bind_profiled_host",
    "rollback_profiled_host",
    "rollback_runner_reassignment",
    "reassign_runner",
}
_CREATORS = {"create_conversation", "create_session_with_agent"}

# Ordinals distinguish multiple references to one writer in a file.
_COVERED = {
    (_CORE, "reassign_runner", 2),
    (_CORE, "replace_runner_id", 2),
    (_CORE, "replace_runner_id", 3),
}
_EXCLUDED = {
    ("child_session_recovery.py", "replace_runner_id", 1): "system-chosen: inherits parent runner",
    (_HELPERS, "replace_runner_id", 1): "system-chosen: generates relaunch runner",
    (_HELPERS, "replace_runner_id", 2): "system-chosen: restores move claim",
    (_HELPERS, "bind_profiled_host", 1): "system-chosen: omits runner id",
    (_ORCHESTRATION, "replace_runner_id", 1): "system-chosen: inherits ancestor runner",
    (_ORCHESTRATION, "set_runner_id", 1): "system-chosen: inherits side chat source runner",
    (_ORCHESTRATION, "replace_runner_id", 2): "system-chosen: inherits side chat source runner",
    ("routes/hosts.py", "rollback_profiled_host", 1): "system-chosen: restores prior binding",
    ("routes/hosts.py", "set_runner_id", 1): "system-chosen: generates launch runner",
    ("routes/hosts.py", "bind_profiled_host", 1): "system-chosen: generates launch runner",
    (_CORE, "replace_runner_id", 1): "system-chosen: generates move claim",
    (_CORE, "set_runner_id", 1): "system-chosen: generates launch runner",
    (_CORE, "reassign_runner", 1): "clears runner id",
    (_CORE, "rollback_runner_reassignment", 1): "system-chosen: restores prior binding",
    (_CORE, "replace_runner_id", 4): "system-chosen: restores prior binding",
    (_CORE, "replace_runner_id", 5): "system-chosen: restores prior binding",
    (_CORE, "replace_runner_id", 6): "system-chosen: generates move claim",
    ("sandbox_profiles.py", "reassign_runner_with_host", 1): "delegates from covered profile bind",
    ("sandbox_profiles.py", "bind_profiled_host", 1): "system-chosen: omits runner id",
    (_HELPERS, "create_conversation", 1): "system-chosen: inherits parent runner",
    (_HELPERS, "create_conversation", 2): "system-chosen: inherits parent runner",
    (_HELPERS, "create_conversation", 3): "system-chosen: inherits parent runner",
    (_HELPERS, "create_conversation", 4): "system-chosen: inherits parent runner",
    (_HELPERS, "create_conversation", 5): "system-chosen: inherits parent runner",
    (_HELPERS, "create_session_with_agent", 1): "system-chosen: inherits parent runner",
    (_HELPERS, "create_conversation", 6): "system-chosen: inherits parent runner",
    (_ORCHESTRATION, "create_conversation", 1): "system-chosen: inherits parent runner",
}


def test_runner_binding_inventory() -> None:
    root = Path(__file__).resolve().parents[2] / "omnigent/server"
    sites: dict[tuple[str, str, int], ast.AST] = {}
    for path in sorted(root.rglob("*.py")):
        tree = ast.parse(path.read_text())
        ordinals: Counter[str] = Counter()
        for node in sorted(ast.walk(tree), key=lambda item: getattr(item, "lineno", 0)):
            name = None
            if isinstance(node, ast.Attribute) and node.attr in _WRITERS:
                name = node.attr
            elif isinstance(node, ast.Call) and any(
                keyword.arg == "runner_id" for keyword in node.keywords
            ):
                references = [node.func, *node.args]
                name = next(
                    (
                        ref.attr
                        for ref in references
                        if isinstance(ref, ast.Attribute) and ref.attr in _CREATORS
                    ),
                    None,
                )
            if name is not None:
                ordinals[name] += 1
                sites[(path.relative_to(root).as_posix(), name, ordinals[name])] = node
    assert sites.keys() == _COVERED | _EXCLUDED.keys()

    tree = ast.parse((root / _CORE).read_text())
    update = next(
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.AsyncFunctionDef) and node.name == "_update_session"
    )
    binding = next(
        node
        for node in ast.walk(update)
        if isinstance(node, ast.If) and ast.unparse(node.test) == "body.runner_id == ''"
    )
    checks = [
        node
        for statement in binding.orelse
        for node in ast.walk(statement)
        if isinstance(node, ast.Await)
        and isinstance(node.value, ast.Call)
        and isinstance(node.value.func, ast.Name)
        and node.value.func.id == "_check_session_placement"
    ]
    assert len(checks) == 1
    check = checks[0]
    assert isinstance(check.value, ast.Call)
    assert [ast.unparse(arg) for arg in check.value.args] == ["request", "conv", "runner_id"]
    validation = next(
        node
        for statement in binding.orelse
        for node in ast.walk(statement)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "_registered_runner_id"
    )
    assert validation.lineno < check.lineno
    # The check must be an unconditional statement before all three binding alternatives.
    assert any(isinstance(stmt, ast.Expr) and stmt.value is check for stmt in binding.orelse)
    for site in _COVERED:
        assert check.lineno < sites[site].lineno <= binding.end_lineno


@pytest.mark.parametrize("side_chat", [False, True])
@pytest.mark.parametrize("asynchronous", [False, True])
@pytest.mark.parametrize("allow", [False, True])
async def test_session_placement(
    tunnel_three_layer_stack: _TunnelStack,
    side_chat: bool,
    asynchronous: bool,
    allow: bool,
) -> None:
    app, client = tunnel_three_layer_stack.ap_app, tunnel_three_layer_stack.ap_client
    agent = await create_test_agent(
        client, executor={"type": "omnigent", "config": {"harness": "claude-sdk"}}
    )
    store = get_conversation_store()
    source = store.create_conversation(agent_id=agent["id"], runner_id=_RUNNER_ID)
    labels = {SIDE_CHAT_LABEL_KEY: "1", SIDE_CHAT_SOURCE_LABEL_KEY: source.id} if side_chat else {}
    conversation = store.create_conversation(
        agent_id=agent["id"], runner_id="runner-old", labels=labels
    )

    def check(request: Request, session_id: str, runner_id: str) -> None:
        assert request.method == "PATCH"
        assert session_id == conversation.id and runner_id == _RUNNER_ID
        if not allow:
            raise HTTPException(409, detail={"placement": "refused"})

    async def async_check(request: Request, session_id: str, runner_id: str) -> None:
        await asyncio.sleep(0)
        check(request, session_id, runner_id)

    app.state.session_placement_check = async_check if asynchronous else check
    response = await client.patch(
        f"/v1/sessions/{conversation.id}", json={"runner_id": f" {_RUNNER_ID} "}
    )
    assert response.status_code == (200 if allow else 409), response.text
    if not allow:
        assert response.json()["detail"] == {"placement": "refused"}
    saved = store.get_conversation(conversation.id)
    assert saved is not None and saved.runner_id == (_RUNNER_ID if allow else "runner-old")


@pytest.mark.parametrize("runner_id", [_RUNNER_ID, "", None])
async def test_session_placement_unchanged_target(
    tunnel_three_layer_stack: _TunnelStack, runner_id: str | None
) -> None:
    app, client = tunnel_three_layer_stack.ap_app, tunnel_three_layer_stack.ap_client
    agent = await create_test_agent(
        client, executor={"type": "omnigent", "config": {"harness": "claude-sdk"}}
    )
    store = get_conversation_store()
    conversation = store.create_conversation(agent_id=agent["id"], runner_id=_RUNNER_ID)

    async def refuse(request: Request, session_id: str, runner_id: str) -> None:
        raise HTTPException(409, detail="refused")

    app.state.session_placement_check = refuse
    response = await client.patch(f"/v1/sessions/{conversation.id}", json={"runner_id": runner_id})
    assert response.status_code == 200, response.text
    saved = store.get_conversation(conversation.id)
    assert saved is not None and saved.runner_id == (None if runner_id == "" else _RUNNER_ID)
