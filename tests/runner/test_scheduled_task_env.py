"""A session an automation runs or launched carries its task id in OMNIGENT_SCHEDULED_TASK_ID."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from omnigent.entities import Conversation
from omnigent.runner.app import create_runner_app
from omnigent.runner.resource_registry import SCHEDULED_TASK_ID_ENV_VAR, SessionResourceRegistry
from omnigent.runner.session_init_protocol import build_runner_session_init_payload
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


@pytest.mark.parametrize(
    "label", [SCHEDULED_TASK_ORIGIN_LABEL_KEY, SCHEDULED_TASK_LAUNCH_LABEL_KEY]
)
async def test_an_automation_session_launches_with_its_task_id(label: str) -> None:
    registry = SessionResourceRegistry()

    await asyncio.wait_for(_initialize(registry, {label: "st_1"}), timeout=60)

    assert registry.client_surface_env("conv")[SCHEDULED_TASK_ID_ENV_VAR] == "st_1"
    assert SCHEDULED_TASK_ID_ENV_VAR not in registry.client_surface_env("other")


async def test_the_automation_a_session_runs_for_wins_over_the_one_that_launched_it() -> None:
    registry = SessionResourceRegistry()
    labels = {SCHEDULED_TASK_ORIGIN_LABEL_KEY: "st_own", SCHEDULED_TASK_LAUNCH_LABEL_KEY: "st_up"}

    await asyncio.wait_for(_initialize(registry, labels), timeout=60)

    assert registry.client_surface_env("conv")[SCHEDULED_TASK_ID_ENV_VAR] == "st_own"


async def test_a_session_without_the_labels_launches_without_a_task_id() -> None:
    registry = SessionResourceRegistry()

    await asyncio.wait_for(_initialize(registry, {}), timeout=60)

    assert SCHEDULED_TASK_ID_ENV_VAR not in registry.client_surface_env("conv")


async def test_a_reinit_without_the_labels_drops_the_task_id() -> None:
    registry = SessionResourceRegistry()
    await asyncio.wait_for(
        _initialize(registry, {SCHEDULED_TASK_ORIGIN_LABEL_KEY: "st_1"}), timeout=60
    )

    await asyncio.wait_for(_initialize(registry, {}), timeout=60)

    assert SCHEDULED_TASK_ID_ENV_VAR not in registry.client_surface_env("conv")


async def test_session_cleanup_drops_the_task_id() -> None:
    registry = SessionResourceRegistry()
    registry.set_scheduled_task_id("conv", "st_1")

    await registry.cleanup_session("conv")

    assert SCHEDULED_TASK_ID_ENV_VAR not in registry.client_surface_env("conv")
