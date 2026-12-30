"""A session an automation runs or launched carries its task id in OMNIGENT_SCHEDULED_TASK_ID."""

from __future__ import annotations

import asyncio
import tempfile
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from omnigent.entities import Conversation
from omnigent.runner.app import create_runner_app
from omnigent.runner.identity import (
    EXECUTION_SOURCE_ENV_VAR,
    OMNIGENT_SESSION_ENV_VAR,
    RUNNER_ID_ENV_VAR,
)
from omnigent.runner.resource_registry import SCHEDULED_TASK_ID_ENV_VAR, SessionResourceRegistry
from omnigent.runner.session_init_protocol import build_runner_session_init_payload
from omnigent.runtime.harnesses.process_manager import _build_harness_spawn_env
from omnigent.stores.conversation_store import (
    SCHEDULED_TASK_LAUNCH_LABEL_KEY,
    SCHEDULED_TASK_ORIGIN_LABEL_KEY,
)


async def _initialize(registry: SessionResourceRegistry, labels: dict[str, str]) -> None:
    conversation = Conversation(
        id="conv",
        created_at=0,
        updated_at=0,
        root_conversation_id="conv",
        agent_id="agent",
        labels=labels,
    )
    body = {
        "session_id": "conv",
        "agent_id": "agent",
        **build_runner_session_init_payload(conversation, server_version="test"),
    }
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _request: httpx.Response(404)),
        base_url="http://server.test",
    ) as server:
        # Starts no harness: only what the init keeps for later launches is under test.
        process_manager = Mock(get_client=AsyncMock())
        app = create_runner_app(
            process_manager=process_manager, server_client=server, resource_registry=registry
        )
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://runner.test"
        ) as runner:
            response = await runner.post("/v1/sessions", json=body)
            assert response.is_success, response.text


@pytest.fixture
def _runner_started_with_an_inherited_task_id(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Start the runner from an environment that already carries a task id.

    A runner launched from inside an automation session's harness inherits that session's
    OMNIGENT_SCHEDULED_TASK_ID.
    """
    import omnigent.runner._entry as entry_mod

    class _FakeProcessManager:
        instance_dir = tmp_path

    monkeypatch.setenv(SCHEDULED_TASK_ID_ENV_VAR, "st_inherited")
    monkeypatch.setenv("RUNNER_SERVER_URL", "http://server.test")
    monkeypatch.setenv("OMNIGENT_CONFIG_HOME", str(tmp_path))
    # Leaves other runners' terminals and bridge dirs alone.
    monkeypatch.setenv("OMNIGENT_RUNNER_HOST_OWNS_GLOBAL_CLEANUP", "1")
    # Startup writes or removes these; recording them first restores them afterwards.
    for name in (RUNNER_ID_ENV_VAR, OMNIGENT_SESSION_ENV_VAR, EXECUTION_SOURCE_ENV_VAR):
        monkeypatch.setenv(name, "")
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    monkeypatch.setattr(
        "omnigent.runtime.harnesses.process_manager.HarnessProcessManager", _FakeProcessManager
    )
    monkeypatch.setattr("omnigent.runner.identity.get_stable_runner_id", lambda: "runner-test-id")

    entry_mod.create_app(auth_resolved=True)


def _launch_env(registry: SessionResourceRegistry, session_id: str = "conv") -> dict[str, str]:
    """The environment a harness launched for the session gets."""
    return _build_harness_spawn_env(registry.client_surface_env(session_id))


@pytest.mark.usefixtures("_runner_started_with_an_inherited_task_id")
async def test_an_unlabeled_session_does_not_launch_with_an_inherited_task_id() -> None:
    registry = SessionResourceRegistry()

    await asyncio.wait_for(_initialize(registry, {}), timeout=60)

    assert SCHEDULED_TASK_ID_ENV_VAR not in _launch_env(registry)


@pytest.mark.usefixtures("_runner_started_with_an_inherited_task_id")
async def test_an_unlabeled_reinit_does_not_fall_back_to_an_inherited_task_id() -> None:
    registry = SessionResourceRegistry()
    await asyncio.wait_for(
        _initialize(registry, {SCHEDULED_TASK_ORIGIN_LABEL_KEY: "st_1"}), timeout=60
    )

    await asyncio.wait_for(_initialize(registry, {}), timeout=60)

    assert SCHEDULED_TASK_ID_ENV_VAR not in _launch_env(registry)


@pytest.mark.usefixtures("_runner_started_with_an_inherited_task_id")
@pytest.mark.parametrize(
    ("labels", "task_id"),
    [
        ({SCHEDULED_TASK_ORIGIN_LABEL_KEY: "st_1"}, "st_1"),
        ({SCHEDULED_TASK_LAUNCH_LABEL_KEY: "st_1"}, "st_1"),
        (
            {SCHEDULED_TASK_ORIGIN_LABEL_KEY: "st_own", SCHEDULED_TASK_LAUNCH_LABEL_KEY: "st_up"},
            "st_own",
        ),
    ],
    ids=["runs-for", "launched-by", "runs-for-wins"],
)
async def test_a_labeled_session_launches_with_its_own_task_id_over_an_inherited_one(
    labels: dict[str, str], task_id: str
) -> None:
    """The automation a session runs for wins over the one that launched it, until cleanup."""
    registry = SessionResourceRegistry()

    await asyncio.wait_for(_initialize(registry, labels), timeout=60)

    assert _launch_env(registry)[SCHEDULED_TASK_ID_ENV_VAR] == task_id
    assert SCHEDULED_TASK_ID_ENV_VAR not in _launch_env(registry, "other")

    await registry.cleanup_session("conv")

    assert SCHEDULED_TASK_ID_ENV_VAR not in _launch_env(registry)
