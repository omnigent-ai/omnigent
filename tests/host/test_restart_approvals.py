"""Restart cancellation is session-bound and never replays a command."""

from __future__ import annotations

import json

import httpx
import pytest

from omnigent.host.restart_approvals import RESTART_NOTICE, retire_restart_approvals


def _session(session_id: str, **overrides: object) -> dict[str, object]:
    return {
        "id": session_id,
        "host_id": "our-host",
        "runner_id": "dead-runner",
        "agent_name": "codex-native-ui",
        "external_session_id": "native-id",
        "created_at": 1,
        "pending_elicitations_count": 1,
        **overrides,
    }


@pytest.mark.parametrize(
    "agent_name", ["codex-native-ui", "claude-native-ui", "opencode-native-ui"]
)
async def test_cancel_all_old_approvals_before_one_native_notice(agent_name: str) -> None:
    calls: list[tuple[str, str, object]] = []

    def handle(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content) if request.content else None
        calls.append((request.method, request.url.path, body))
        if request.url.path == "/v1/sessions":
            return httpx.Response(200, json={"data": [_session("session", agent_name=agent_name)]})
        if request.method == "GET":
            return httpx.Response(
                200,
                json={
                    **_session("session", agent_name=agent_name),
                    "pending_elicitations": [
                        {"elicitation_id": "one"},
                        {"elicitation_id": "two"},
                        {"elicitation_id": "child", "params": {"target_session_id": "child"}},
                    ],
                },
            )
        return httpx.Response(202, json={"queued": False})

    async with httpx.AsyncClient(
        base_url="https://test", transport=httpx.MockTransport(handle)
    ) as c:
        assert (
            await retire_restart_approvals(
                c, host_id="our-host", started_at=10, runner_is_live=lambda _: False
            )
            == 1
        )
    posts = [(path, body) for method, path, body in calls if method == "POST"]
    assert posts == [
        ("/v1/sessions/session/elicitations/one/resolve", {"action": "cancel"}),
        ("/v1/sessions/session/elicitations/two/resolve", {"action": "cancel"}),
        (
            "/v1/sessions/session/events",
            {
                "type": "message",
                "data": {
                    "role": "user",
                    "content": [{"type": "input_text", "text": RESTART_NOTICE}],
                },
            },
        ),
    ]


async def test_ignore_other_hosts_new_sessions_and_surviving_runners() -> None:
    calls: list[str] = []

    def handle(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        assert request.method == "GET"
        assert request.url.path == "/v1/sessions"
        return httpx.Response(
            200,
            json={
                "data": [
                    _session("other", host_id="other-host"),
                    # Integer created_at == 10 falls in the fractional startup second 10.7.
                    _session("new", created_at=10),
                    _session("live", runner_id="live-runner"),
                    _session("idle", pending_elicitations_count=0),
                    _session("unnamed", external_session_id=None),
                    # Native harness with Elicitation.NONE and non-native agent are excluded.
                    _session("no-approvals-harness", agent_name="pi-native-ui"),
                    _session("custom-agent", agent_name="custom-sdk-agent"),
                ]
            },
        )

    async with httpx.AsyncClient(
        base_url="https://test", transport=httpx.MockTransport(handle)
    ) as c:
        assert (
            await retire_restart_approvals(
                c,
                host_id="our-host",
                started_at=10.7,
                runner_is_live=lambda r: r == "live-runner",
            )
            == 0
        )
    assert calls == ["/v1/sessions"]


async def test_retires_child_approval_using_inherited_parent_host() -> None:
    calls: list[tuple[str, str, object]] = []
    parent_row = _session(
        "parent",
        host_id="our-host",
        runner_id="dead-runner",
        agent_name="codex-native-ui",
        external_session_id="thread-parent",
        created_at=1,
        pending_elicitations_count=0,
    )
    child_row = _session(
        "child",
        host_id=None,
        parent_session_id="parent",
        runner_id="dead-runner",
        agent_name="codex-native-ui",
        external_session_id=None,
        labels={
            "omnigent.wrapper": "codex-native-ui-subagent",
            "omnigent.codex_native.subagent_thread_id": "thread-child",
        },
        created_at=2,
        pending_elicitations_count=1,
    )

    def handle(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content) if request.content else None
        calls.append((request.method, request.url.path, body))
        if request.url.path == "/v1/sessions":
            # Newest-first order: child appears before parent, matching GET /v1/sessions default.
            return httpx.Response(200, json={"data": [child_row, parent_row]})
        if request.method == "GET" and request.url.path == "/v1/sessions/child":
            return httpx.Response(
                200,
                json={
                    **child_row,
                    "kind": "sub_agent",
                    "root_conversation_id": "parent",
                    "pending_elicitations": [{"elicitation_id": "child-approval"}],
                },
            )
        if request.method == "GET" and request.url.path == "/v1/sessions/parent":
            return httpx.Response(
                200,
                json={
                    **parent_row,
                    "kind": "default",
                    "pending_elicitations": [
                        {
                            "elicitation_id": "child-approval",
                            "params": {"target_session_id": "child"},
                        }
                    ],
                },
            )
        return httpx.Response(202, json={"queued": False})

    async with httpx.AsyncClient(
        base_url="https://test", transport=httpx.MockTransport(handle)
    ) as c:
        assert (
            await retire_restart_approvals(
                c, host_id="our-host", started_at=10.5, runner_is_live=lambda _: False
            )
            == 1
        )
    posts = [(path, body) for method, path, body in calls if method == "POST"]
    assert posts == [
        ("/v1/sessions/child/elicitations/child-approval/resolve", {"action": "cancel"}),
        (
            "/v1/sessions/child/events",
            {
                "type": "message",
                "data": {
                    "role": "user",
                    "content": [{"type": "input_text", "text": RESTART_NOTICE}],
                },
            },
        ),
    ]


async def test_follows_mirrored_child_approval_without_cancelling_on_parent() -> None:
    calls: list[tuple[str, str, object]] = []
    parent_row = _session(
        "parent",
        host_id="our-host",
        runner_id="dead-runner",
        agent_name="codex-native-ui",
        external_session_id="thread-parent",
        created_at=1,
        pending_elicitations_count=1,
    )
    side_child_snapshot = _session(
        "side-child",
        host_id=None,
        kind="default",
        runner_id="dead-runner",
        agent_name="codex-native-ui",
        external_session_id=None,
        labels={
            "omnigent.side_chat": "1",
            "omnigent.side_chat.source_id": "parent",
            "omnigent.codex_native.subagent_thread_id": "thread-side",
        },
        created_at=2,
        pending_elicitations_count=1,
        pending_elicitations=[{"elicitation_id": "side-approval"}],
    )

    def handle(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content) if request.content else None
        calls.append((request.method, request.url.path, body))
        if request.url.path == "/v1/sessions":
            # Side chats are omitted from GET /v1/sessions; only parent appears in the list.
            return httpx.Response(200, json={"data": [parent_row]})
        if request.method == "GET" and request.url.path == "/v1/sessions/parent":
            return httpx.Response(
                200,
                json={
                    **parent_row,
                    "kind": "default",
                    "pending_elicitations": [
                        {
                            "elicitation_id": "side-approval",
                            "params": {"target_session_id": "side-child"},
                        }
                    ],
                },
            )
        if request.method == "GET" and request.url.path == "/v1/sessions/side-child":
            return httpx.Response(200, json=side_child_snapshot)
        return httpx.Response(202, json={"queued": False})

    async with httpx.AsyncClient(
        base_url="https://test", transport=httpx.MockTransport(handle)
    ) as c:
        assert (
            await retire_restart_approvals(
                c, host_id="our-host", started_at=10.5, runner_is_live=lambda _: False
            )
            == 1
        )
    posts = [(path, body) for method, path, body in calls if method == "POST"]
    assert posts == [
        ("/v1/sessions/side-child/elicitations/side-approval/resolve", {"action": "cancel"}),
        (
            "/v1/sessions/side-child/events",
            {
                "type": "message",
                "data": {
                    "role": "user",
                    "content": [{"type": "input_text", "text": RESTART_NOTICE}],
                },
            },
        ),
    ]


async def test_ignores_child_whose_parent_belongs_to_another_host() -> None:
    calls: list[tuple[str, str]] = []
    other_parent = _session("other-parent", host_id="other-host", pending_elicitations_count=0)
    child = _session(
        "child",
        host_id=None,
        parent_session_id="other-parent",
        external_session_id=None,
        labels={"omnigent.codex_native.subagent_thread_id": "thread-child"},
        pending_elicitations_count=1,
    )

    def handle(request: httpx.Request) -> httpx.Response:
        calls.append((request.method, request.url.path))
        if request.url.path == "/v1/sessions":
            return httpx.Response(200, json={"data": [child, other_parent]})
        if request.url.path == "/v1/sessions/child":
            return httpx.Response(
                200,
                json={
                    **child,
                    "kind": "sub_agent",
                    "pending_elicitations": [{"elicitation_id": "other-child-approval"}],
                },
            )
        if request.url.path == "/v1/sessions/other-parent":
            return httpx.Response(200, json={**other_parent, "kind": "default"})
        raise AssertionError(f"Unexpected request: {request.method} {request.url.path}")

    async with httpx.AsyncClient(
        base_url="https://test", transport=httpx.MockTransport(handle)
    ) as c:
        assert (
            await retire_restart_approvals(
                c, host_id="our-host", started_at=10.5, runner_is_live=lambda _: False
            )
            == 0
        )
    assert all(method == "GET" for method, _ in calls)


async def test_failed_cancellation_never_sends_notice_or_retries_command() -> None:
    posts: list[str] = []

    def handle(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            posts.append(request.url.path)
            return httpx.Response(503)
        if request.url.path == "/v1/sessions":
            return httpx.Response(200, json={"data": [_session("session")]})
        return httpx.Response(
            200, json={**_session("session"), "pending_elicitations": [{"elicitation_id": "one"}]}
        )

    async with httpx.AsyncClient(
        base_url="https://test", transport=httpx.MockTransport(handle)
    ) as c:
        assert (
            await retire_restart_approvals(
                c, host_id="our-host", started_at=10, runner_is_live=lambda _: False
            )
            == 0
        )
    assert posts == ["/v1/sessions/session/elicitations/one/resolve"]


async def test_paginate_without_touching_other_host_sessions() -> None:
    pages: list[str | None] = []

    def handle(request: httpx.Request) -> httpx.Response:
        pages.append(request.url.params.get("after"))
        if len(pages) == 1:
            return httpx.Response(200, json={"data": [], "has_more": True, "last_id": "cursor"})
        return httpx.Response(200, json={"data": []})

    async with httpx.AsyncClient(
        base_url="https://test", transport=httpx.MockTransport(handle)
    ) as c:
        await retire_restart_approvals(
            c, host_id="our-host", started_at=10, runner_is_live=lambda _: False
        )
    assert pages == [None, "cursor"]


async def test_ambiguous_notice_failure_is_not_retried() -> None:
    posts: list[str] = []

    def handle(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            posts.append(request.url.path)
            if request.url.path.endswith("/events"):
                raise httpx.ReadTimeout("reply lost", request=request)
            return httpx.Response(202)
        if request.url.path == "/v1/sessions":
            return httpx.Response(200, json={"data": [_session("session")]})
        return httpx.Response(
            200, json={**_session("session"), "pending_elicitations": [{"elicitation_id": "one"}]}
        )

    async with httpx.AsyncClient(
        base_url="https://test", transport=httpx.MockTransport(handle)
    ) as c:
        assert (
            await retire_restart_approvals(
                c, host_id="our-host", started_at=10, runner_is_live=lambda _: False
            )
            == 0
        )
    assert posts == [
        "/v1/sessions/session/elicitations/one/resolve",
        "/v1/sessions/session/events",
    ]
