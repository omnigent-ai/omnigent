"""Helpers shared by the omnigent-a2ui tests."""

from __future__ import annotations

import io
import json
import tarfile

import httpx
import yaml


def agent_bundle(name: str, *, tool_groups: dict[str, bool] | None = None) -> bytes:
    """A one-file agent bundle (tar.gz), optionally with tool groups."""
    config: dict[str, object] = {
        "spec_version": 1,
        "name": name,
        # Spec validation needs a model; tests never call it.
        "llm": {"model": name, "connection": {"api_key": "test-key"}},
        "executor": {"config": {"harness": "claude-sdk"}},
    }
    if tool_groups is not None:
        config["tool_groups"] = tool_groups
    data = yaml.safe_dump(config).encode()
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        info = tarfile.TarInfo("config.yaml")
        info.size = len(data)
        archive.addfile(info, io.BytesIO(data))
    return buffer.getvalue()


async def create_session(client: httpx.AsyncClient, headers: dict[str, str] | None = None) -> str:
    """Create a session over the API with a fresh agent bundle; returns its id."""
    response = await client.post(
        "/v1/sessions",
        data={"metadata": json.dumps({})},
        files={"bundle": ("agent.tar.gz", agent_bundle("test-agent"), "application/gzip")},
        headers=headers,
    )
    assert response.status_code == 201, response.text
    return response.json()["session_id"]
