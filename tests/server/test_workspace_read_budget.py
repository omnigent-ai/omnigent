"""The server stamps its read budget on the pull request calls it forwards to a host."""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

import pytest

from omnigent.api.workspace.v1alpha1 import workspace_pb2 as pb
from omnigent.host.frames import HostWorkspaceReplyFrame
from omnigent.server import feature_flags
from omnigent.server.workspace_api import HostTarget, HostWorkspaceService


class _Registry:
    """Takes each frame the server sends, and answers it as done."""

    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []

    def send_text(self, host: Any, frame: str) -> None:
        call = json.loads(frame)
        self.sent.append(call)
        host.pending_workspace_calls[call["request_id"]].put_nowait(
            HostWorkspaceReplyFrame(call["request_id"], done=True)
        )


async def _forwarded(session_id: str | None) -> dict[str, Any]:
    registry = _Registry()
    host = SimpleNamespace(pending_workspace_calls={})
    service = HostWorkspaceService(
        HostTarget(registry, host, "~/app"),  # type: ignore[arg-type]
        content_search=False,
    )
    async for _ in service._forward(
        "GetPullRequest", pb.GetPullRequestRequest(), session_id=session_id
    ):
        pass
    (frame,) = registry.sent
    return frame


@pytest.mark.parametrize(
    ("features", "stamp"),
    [("", True), ("-github_read_budget", False), ("github_etag_reads", True)],
    ids=["on", "off", "etag-reads-on"],
)
async def test_a_pull_request_call_carries_the_servers_read_budget(
    monkeypatch: pytest.MonkeyPatch, features: str, stamp: bool
) -> None:
    flags = feature_flags.resolve_feature_flags({feature_flags.FEATURES_ENV_VAR: features})
    monkeypatch.setattr(feature_flags, "_serving_feature_flags", lambda: flags)

    forwarded = await _forwarded("conv_1")
    assert forwarded["github_read_budget"] is stamp
    assert forwarded["github_etag_reads"] is (features == "github_etag_reads")
    # Only pull request calls, which name the session, carry them.
    unnamed = await _forwarded(None)
    assert "github_read_budget" not in unnamed and "github_etag_reads" not in unnamed
