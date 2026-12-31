"""A bundled child session create warms the agent cache from the uploaded bundle."""

from __future__ import annotations

import httpx
import pytest

from omnigent.runtime import get_agent_cache, get_agent_store
from omnigent.stores.artifact_store.local import LocalArtifactStore
from tests._helpers.session import post_session_bundle
from tests.server.helpers import build_agent_bundle

_EXECUTOR = {"type": "omnigent", "config": {"harness": "claude-sdk"}, "model": "test-model"}


async def test_bundled_child_create_warms_the_agent_cache_from_the_upload(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A child upload's agent resolves from cache even before the store serves its bundle."""
    parent = await post_session_bundle(
        client.post,
        "/v1/sessions",
        build_agent_bundle(name="parent", executor=_EXECUTOR, include_llm=False),
        metadata={},
    )
    assert parent.status_code == 201, parent.text

    written: set[str] = set()
    real_put, real_get = LocalArtifactStore.put, LocalArtifactStore.get

    def put(self: LocalArtifactStore, location: str, data: bytes) -> None:
        written.add(location)
        real_put(self, location, data)

    def lagging_get(self: LocalArtifactStore, location: str) -> bytes:
        # An eventually consistent store that can't yet serve its own put().
        if location in written:
            raise KeyError(location)
        return real_get(self, location)

    # The app and the runtime each hold a store instance; patch both.
    monkeypatch.setattr(LocalArtifactStore, "put", put)
    monkeypatch.setattr(LocalArtifactStore, "get", lagging_get)

    # A child upload gets its own agent row, stored by this create.
    child = await post_session_bundle(
        client.post,
        "/v1/sessions",
        build_agent_bundle(name="bundled-child", executor=_EXECUTOR, include_llm=False),
        metadata={"parent_session_id": parent.json()["session_id"]},
    )
    assert child.status_code == 201, child.text
    agent = get_agent_store().get(child.json()["agent_id"])
    assert agent is not None and agent.bundle_location in written
    spec = get_agent_cache().peek_spec(agent.id, agent.bundle_location)
    assert spec is not None and spec.name == "bundled-child"
