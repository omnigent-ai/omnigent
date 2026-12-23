"""Regression: a sub-agent turn must not warn or fail when it already holds the child.

Field symptom (polly dispatching a sub-agent): every turn of a healthy child
session logged

    Sub-agent '<name>' for session <id> did not resolve in the parent spec;
    falling back to the parent spec (child runs with the parent's prompt,
    tools and harness).

even though the sub-agent is declared in the bundle. The warning is a false
positive. Whatever primes ``_session_spec_cache`` first — ``POST
/v1/sessions``, ``_resolve_session_spec_entry`` behind a resource read, or an
earlier turn — resolves the PARENT tree, swaps to the named sub-spec, and
caches the CHILD. The turn path then reads that cached spec and searches it
*again* for the sub-agent name; ``_find_spec_by_name`` only walks
``spec.sub_agents``, and the child has no child of its own, so the lookup
always misses and the warning fires on a session that resolved perfectly.

A genuine miss now fails the turn as ``sub_agent_unresolved`` instead of
booting the child as a clone of its parent, so the turn path must tell the
two apart: it still looks the sub-agent up unconditionally and swaps
whenever it resolves, and refuses only a miss on a freshly resolved parent.
A native transcript mirror's display name never resolves either, so a miss
is refused only when session metadata read after it says the session is not
a mirror; unreadable metadata fails retryably instead.

Gating the LOOKUP on that same name check would be wrong, which is what the
third test pins. A root may legally share its sub-agent's name — the
uniqueness check never compares the root's own name — and
``_find_spec_by_name`` still resolves the child there, so skipping the lookup
drops a swap that would have succeeded and boots the child as a parent clone
with no warning at all.

The reported bundle was polly's ``pi`` worker; the defect is in the warning
gate and is independent of the child's harness, so these tests use the
``claude_code`` / ``claude-native`` child that the rest of the runner suite
already exercises hermetically.
"""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Any

import pytest

from omnigent.runner import create_runner_app
from omnigent.spec.types import AgentSpec, ExecutorSpec
from tests.runner.conftest import (
    _FakeProcessManager,
    _runner_client,
    _ScriptedHarnessClient,
    _sse,
)
from tests.runner.helpers import NullServerClient

PARENT_AGENT_ID = "ag_polly"
CHILD_SESSION_ID = "conv_child_worker"
SUB_AGENT_NAME = "claude_code"
CHILD_HARNESS = "claude-native"
UNRESOLVABLE_SUB_AGENT_NAME = "renamed_worker"
_WARNING_FRAGMENT = "is not declared in parent spec"

# A root may legally carry its own sub-agent's name: the uniqueness check
# (``_check_unique_sub_agent_names``) seeds its ``seen`` set empty and only
# walks ``spec.sub_agents``, so the root's name is never compared.
SHADOWED_NAME = "pi"
SHADOWED_SESSION_ID = "conv_child_shadowed"


def _orchestrator_spec_tree() -> AgentSpec:
    """Parent orchestrator (``claude-sdk``) with one declared sub-agent."""
    child = AgentSpec(
        spec_version=1,
        name=SUB_AGENT_NAME,
        executor=ExecutorSpec(type="omnigent", config={"harness": CHILD_HARNESS}),
    )
    return AgentSpec(
        spec_version=1,
        name="polly",
        executor=ExecutorSpec(type="omnigent", config={"harness": "claude-sdk"}),
        sub_agents=[child],
    )


async def _parent_spec_resolver(agent_id: str, session_id: str | None = None) -> AgentSpec:
    """Resolve any agent_id to the parent tree, as the live server does."""
    del agent_id, session_id
    return _orchestrator_spec_tree()


class _SubAgentSnapshotServer(NullServerClient):
    """Server client whose session GET carries ``sub_agent_name``.

    :param sub_agent_name: The name the snapshot reports for the child
        session, e.g. ``"claude_code"``.
    """

    def __init__(self, sub_agent_name: str) -> None:
        self._sub_agent_name = sub_agent_name

    class _Resp:
        def __init__(self, payload: dict[str, Any]) -> None:
            self.status_code = 200
            self._payload = payload
            self.text = json.dumps(payload)

        def json(self) -> dict[str, Any]:
            return self._payload

        def raise_for_status(self) -> None:
            return None

    async def get(self, url: str, **kwargs: Any) -> Any:
        del kwargs
        u = url.rstrip("/")
        if u.endswith(CHILD_SESSION_ID):
            return self._Resp(
                {
                    "agent_id": PARENT_AGENT_ID,
                    "sub_agent_name": self._sub_agent_name,
                    "parent_session_id": "conv_parent_polly",
                    "created_at": 0,
                    "workspace": None,
                }
            )
        if u.endswith("/items"):
            return self._Resp({"data": [], "has_more": False})
        return super()._Response()


async def _prime_spec_cache_then_turn(
    sub_agent_name: str,
    caplog: pytest.LogCaptureFixture,
) -> tuple[_FakeProcessManager, list[logging.LogRecord]]:
    """Prime the session spec cache, then run one turn; return the turn's logs.

    The resource read stands in for every path that populates
    ``_session_spec_cache`` before the first turn (the live sequence is ``POST
    /v1/sessions``; the web UI's resource panels hit this one). The log
    capture is cleared between the phases so the assertions only see what the
    TURN logged.

    :param sub_agent_name: The name the server snapshot reports.
    :param caplog: pytest log capture, cleared between the phases.
    :returns: ``(process_manager, records_logged_during_the_turn)``.
    """
    pm = _FakeProcessManager(
        _ScriptedHarnessClient(
            [
                _sse({"type": "response.created", "response": {"id": "r1"}}),
                _sse({"type": "response.completed", "response": {"id": "r1"}}),
            ]
        )
    )
    app = create_runner_app(
        process_manager=pm,  # type: ignore[arg-type]
        spec_resolver=_parent_spec_resolver,
        server_client=_SubAgentSnapshotServer(sub_agent_name),  # type: ignore[arg-type]
    )

    with caplog.at_level(logging.WARNING, logger="omnigent.runner.app"):
        async with _runner_client(app) as client:
            primed = await client.get(f"/v1/sessions/{CHILD_SESSION_ID}/resources")
            assert primed.status_code == 200, f"{primed.status_code} {primed.text}"

            # Everything above is setup; only the turn is under test.
            caplog.clear()

            turn = await client.post(
                f"/v1/sessions/{CHILD_SESSION_ID}/events",
                json={
                    "type": "message",
                    "role": "user",
                    "agent_id": PARENT_AGENT_ID,
                    "content": [{"type": "input_text", "text": "hi"}],
                },
            )
            assert turn.status_code == 202, f"{turn.status_code} {turn.text}"

            for _ in range(300):
                if pm.get_client_calls:
                    break
                await asyncio.sleep(0.01)

        records = list(caplog.records)

    return pm, records


@pytest.mark.asyncio
async def test_declared_sub_agent_turn_does_not_warn_about_resolution(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A turn for a DECLARED sub-agent must log no "did not resolve" warning.

    The spec cache already holds the swapped child spec, so the turn's lookup
    finds nothing to swap — a miss that means the child is in hand, not that
    anything fell back to the parent.
    """
    pm, records = await _prime_spec_cache_then_turn(SUB_AGENT_NAME, caplog)

    spurious = [r for r in records if _WARNING_FRAGMENT in r.getMessage()]
    assert not spurious, (
        "turn for a declared sub-agent logged the unresolved-sub-agent "
        f"warning: {[r.getMessage() for r in spurious]!r}. The cached spec is "
        "already the child; searching it for its own name always misses."
    )

    harnesses = [h for (conv, h, _env) in pm.get_client_calls if conv == CHILD_SESSION_ID]
    assert harnesses, "the turn never asked the process manager for a harness"
    assert all(h == CHILD_HARNESS for h in harnesses), (
        f"turn spawned {harnesses!r} for the sub-agent session; expected only "
        f"{CHILD_HARNESS!r} (the child's own harness)."
    )


@pytest.mark.parametrize("prime_first", [True, False], ids=["primed", "cold"])
@pytest.mark.asyncio
async def test_unresolvable_sub_agent_turn_is_refused(prime_first: bool) -> None:
    """A name absent from the tree fails the turn instead of booting the parent.

    Guards the quiet-miss shortcut against over-reach: when the spec in hand
    is the PARENT, the child must not run with the parent's prompt, tools and
    harness. The parent must see a typed failure rather than a completion.

    :param prime_first: Whether a resource read touches the session first,
        as the web UI's resource panels do.
    """
    pm = _FakeProcessManager(
        _ScriptedHarnessClient(
            [
                _sse({"type": "response.created", "response": {"id": "r1"}}),
                _sse({"type": "response.completed", "response": {"id": "r1"}}),
            ]
        )
    )
    app = create_runner_app(
        process_manager=pm,  # type: ignore[arg-type]
        spec_resolver=_parent_spec_resolver,
        server_client=_SubAgentSnapshotServer(UNRESOLVABLE_SUB_AGENT_NAME),  # type: ignore[arg-type]
    )
    async with _runner_client(app) as client:
        if prime_first:
            primed = await client.get(f"/v1/sessions/{CHILD_SESSION_ID}/resources")
            assert primed.status_code == 410, f"{primed.status_code} {primed.text}"
            assert primed.json()["error"]["code"] == "sub_agent_unresolved"
        turn = await client.post(
            f"/v1/sessions/{CHILD_SESSION_ID}/events",
            json={
                "type": "message",
                "role": "user",
                "agent_id": PARENT_AGENT_ID,
                "content": [{"type": "input_text", "text": "hi"}],
            },
        )
        assert turn.status_code == 202, f"{turn.status_code} {turn.text}"
        failure: dict[str, Any] | None = None
        for _ in range(300):
            queue = app.state.session_event_queues.get(CHILD_SESSION_ID)
            while queue is not None and not queue.empty():
                event = queue.get_nowait()
                if event.get("type") == "session.status" and event.get("status") == "failed":
                    failure = event
            if failure is not None:
                break
            await asyncio.sleep(0.01)

    assert not pm.get_client_calls, (
        f"the unresolvable sub-agent ran on {pm.get_client_calls!r}; it must not "
        "boot with the parent's harness."
    )
    assert failure is not None, "the parent never saw the child's turn fail"
    assert failure["error"]["code"] == "sub_agent_unresolved"
    assert UNRESOLVABLE_SUB_AGENT_NAME in failure["error"]["message"]


MIRROR_SESSION_ID = "conv_child_mirror"
MIRROR_LABELS = {"omnigent.wrapper": "claude-code-native-ui-subagent"}


class _ScriptedMirrorSnapshotServer(NullServerClient):
    """Session GETs for a Claude Code mirror whose metadata is not ready at first.

    :param first: ``"outage"`` answers the first GET with HTTP 503;
        ``"malformed"`` with an unparseable HTTP 200 body; ``"no-agent-id"``
        with a 200 that names no agent; ``"unlabelled"`` answers it before
        the mirror labels are stamped.
    """

    def __init__(self, first: str) -> None:
        self._first = first
        self.session_gets = 0

    async def get(self, url: str, **kwargs: Any) -> Any:
        del kwargs
        if not url.rstrip("/").endswith(MIRROR_SESSION_ID):
            return await super().get(url)
        self.session_gets += 1
        ready = self.session_gets > 1
        if self._first == "outage" and not ready:
            return _OutageResp()
        if self._first == "malformed" and not ready:
            return _MalformedResp()
        if self._first == "no-agent-id" and not ready:
            return _SubAgentSnapshotServer._Resp(
                {"sub_agent_name": "general-purpose", "created_at": 0, "labels": {}}
            )
        return _SubAgentSnapshotServer._Resp(
            {
                "agent_id": PARENT_AGENT_ID,
                "sub_agent_name": "general-purpose",
                "parent_session_id": "conv_parent_polly",
                "created_at": 0,
                "workspace": None,
                "labels": MIRROR_LABELS if ready or self._first != "unlabelled" else {},
            }
        )


class _MalformedResp:
    """A session GET that answered HTTP 200 with a body that isn't JSON."""

    status_code = 200
    text = "<html>"

    def json(self) -> dict[str, Any]:
        raise ValueError("not JSON")

    def raise_for_status(self) -> None:
        return None


class _OutageResp:
    """A session GET that failed with HTTP 503."""

    status_code = 503
    text = "unavailable"

    def json(self) -> dict[str, Any]:
        return {}

    def raise_for_status(self) -> None:
        raise RuntimeError("HTTP 503")


@pytest.mark.parametrize("first", ["outage", "malformed", "no-agent-id", "unlabelled"])
@pytest.mark.asyncio
async def test_mirror_is_not_refused_when_its_metadata_lags(first: str) -> None:
    """A native transcript mirror is never refused for metadata it could not read yet.

    A mirror's ``sub_agent_name`` (here Claude Code's ``general-purpose``) is a
    display name that never resolves, so only the server's mirror labels tell
    it apart from a stale child. A metadata outage must fail retryably, and
    labels stamped after an earlier snapshot must still be honoured.

    :param first: How the first session GET misbehaves.
    """
    server = _ScriptedMirrorSnapshotServer(first)
    app = create_runner_app(
        process_manager=_FakeProcessManager(_ScriptedHarnessClient([])),  # type: ignore[arg-type]
        spec_resolver=_parent_spec_resolver,
        server_client=server,  # type: ignore[arg-type]
    )
    async with _runner_client(app) as client:
        if first in ("outage", "malformed", "no-agent-id"):
            body = {
                "session_id": MIRROR_SESSION_ID,
                "agent_id": PARENT_AGENT_ID,
                "sub_agent_name": "general-purpose",
            }
            refused = await client.post("/v1/sessions", json=body)
            assert refused.status_code == 503, refused.text
            assert refused.json()["error"] == "spec_resolver_failed"
            # Nothing was remembered as refused, so the retry initializes.
            retried = await client.post("/v1/sessions", json=body)
            assert retried.status_code == 201, retried.text
        else:
            read = await client.get(f"/v1/sessions/{MIRROR_SESSION_ID}/resources")
            assert read.status_code == 200, f"{read.status_code} {read.text}"
            # One read before the miss, and one fresh read after it.
            assert server.session_gets == 2


def _shadowed_name_spec_tree() -> AgentSpec:
    """A parent whose OWN name equals its sub-agent's name.

    Legal today: ``_check_unique_sub_agent_names`` never adds the root's name
    to the ``seen`` set, so this tree validates clean. ``_find_spec_by_name``
    searches ``spec.sub_agents`` only, so it still resolves the CHILD here —
    the swap must happen, and any name-equality shortcut would skip it.
    """
    child = AgentSpec(
        spec_version=1,
        name=SHADOWED_NAME,
        executor=ExecutorSpec(type="omnigent", config={"harness": CHILD_HARNESS}),
    )
    return AgentSpec(
        spec_version=1,
        name=SHADOWED_NAME,
        executor=ExecutorSpec(type="omnigent", config={"harness": "claude-sdk"}),
        sub_agents=[child],
    )


async def _shadowed_spec_resolver(agent_id: str, session_id: str | None = None) -> AgentSpec:
    """Resolve any agent_id to the name-shadowing parent tree."""
    del agent_id, session_id
    return _shadowed_name_spec_tree()


class _ShadowedSnapshotServer(_SubAgentSnapshotServer):
    """Snapshot server for the name-shadowing session id."""

    def __init__(self) -> None:
        super().__init__(SHADOWED_NAME)

    async def get(self, url: str, **kwargs: Any) -> Any:
        del kwargs
        u = url.rstrip("/")
        if u.endswith(SHADOWED_SESSION_ID):
            return self._Resp(
                {
                    "agent_id": PARENT_AGENT_ID,
                    "sub_agent_name": SHADOWED_NAME,
                    "parent_session_id": "conv_parent_polly",
                    "created_at": 0,
                    "workspace": None,
                }
            )
        if u.endswith("/items"):
            return self._Resp({"data": [], "has_more": False})
        return super(_SubAgentSnapshotServer, self)._Response()


@pytest.mark.asyncio
async def test_sub_agent_sharing_the_parent_name_still_swaps_to_the_child(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A parent named after its own sub-agent must still hand over the CHILD.

    Guards the quiet-the-warning fix against a shortcut that skips the swap
    whenever the spec in hand is *named* for the sub-agent: in this legal
    tree the spec in hand is the PARENT and the swap is still required.
    Skipping it boots the child with the parent's prompt, tools and harness —
    the exact silent parent-clone the warning exists to catch, and the child
    of a coordinator parent then re-dispatches into itself.

    No priming here on purpose: the turn must resolve the parent tree fresh
    from the bound ``agent_id`` (the state where the spec in hand really is
    the parent), which is what makes the missing swap observable.
    """
    pm = _FakeProcessManager(
        _ScriptedHarnessClient(
            [
                _sse({"type": "response.created", "response": {"id": "r1"}}),
                _sse({"type": "response.completed", "response": {"id": "r1"}}),
            ]
        )
    )
    app = create_runner_app(
        process_manager=pm,  # type: ignore[arg-type]
        spec_resolver=_shadowed_spec_resolver,
        server_client=_ShadowedSnapshotServer(),  # type: ignore[arg-type]
    )

    with caplog.at_level(logging.WARNING, logger="omnigent.runner.app"):
        async with _runner_client(app) as client:
            turn = await client.post(
                f"/v1/sessions/{SHADOWED_SESSION_ID}/events",
                json={
                    "type": "message",
                    "role": "user",
                    "agent_id": PARENT_AGENT_ID,
                    "content": [{"type": "input_text", "text": "hi"}],
                },
            )
            assert turn.status_code == 202, f"{turn.status_code} {turn.text}"

            for _ in range(300):
                if pm.get_client_calls:
                    break
                await asyncio.sleep(0.01)

        records = list(caplog.records)

    harnesses = [h for (conv, h, _env) in pm.get_client_calls if conv == SHADOWED_SESSION_ID]
    assert harnesses, "the turn never asked the process manager for a harness"
    assert all(h == CHILD_HARNESS for h in harnesses), (
        f"turn spawned {harnesses!r} for a sub-agent whose parent shares its "
        f"name; expected only {CHILD_HARNESS!r}. A 'claude-sdk' spawn means the "
        "swap was skipped and the child is running as a clone of its parent."
    )

    spurious = [r for r in records if _WARNING_FRAGMENT in r.getMessage()]
    assert not spurious, (
        "the name-shadowing tree resolves its sub-agent fine, yet the turn "
        f"logged: {[r.getMessage() for r in spurious]!r}"
    )


class _RecoveringSnapshotServer(_SubAgentSnapshotServer):
    """Session metadata that is unreadable until ``recovered`` is set."""

    def __init__(self) -> None:
        super().__init__(UNRESOLVABLE_SUB_AGENT_NAME)
        self.recovered = False

    async def get(self, url: str, **kwargs: Any) -> Any:
        if url.rstrip("/").endswith(CHILD_SESSION_ID) and not self.recovered:
            return _OutageResp()
        return await super().get(url, **kwargs)


@pytest.mark.asyncio
async def test_parent_cached_before_the_child_name_is_known_is_refused() -> None:
    """A parent cached while the child's name was unknown never runs as that child.

    A metadata outage hides ``sub_agent_name``, so the first turn resolves and
    caches the parent. Once metadata recovers, with the agent, revision and
    harness unchanged, the next turn knows the undeclared name: it must fail
    as ``sub_agent_unresolved`` without sending anything to a harness.
    """
    pm = _FakeProcessManager(
        _ScriptedHarnessClient(
            [
                _sse({"type": "response.created", "response": {"id": "r1"}}),
                _sse({"type": "response.completed", "response": {"id": "r1"}}),
            ]
        )
    )
    server = _RecoveringSnapshotServer()
    app = create_runner_app(
        process_manager=pm,  # type: ignore[arg-type]
        spec_resolver=_parent_spec_resolver,
        server_client=server,  # type: ignore[arg-type]
    )
    turn_body = {
        "type": "message",
        "role": "user",
        "agent_id": PARENT_AGENT_ID,
        "agent_revision": "rev-1",
        "content": [{"type": "input_text", "text": "hi"}],
    }

    async def settled_status() -> dict[str, Any]:
        for _ in range(300):
            queue = app.state.session_event_queues.get(CHILD_SESSION_ID)
            while queue is not None and not queue.empty():
                event = queue.get_nowait()
                if event.get("type") == "session.status" and event.get("status") in (
                    "idle",
                    "failed",
                ):
                    return event
            await asyncio.sleep(0.01)
        raise AssertionError("the turn never settled")

    async with _runner_client(app) as client:
        first = await client.post(f"/v1/sessions/{CHILD_SESSION_ID}/events", json=turn_body)
        assert first.status_code == 202, first.text
        # Intended: without readable metadata the runner can't know this is a
        # sub-agent session, so the first turn runs as a top-level session.
        assert (await settled_status())["status"] == "idle"
        spawned = len(pm.get_client_calls)

        server.recovered = True
        second = await client.post(f"/v1/sessions/{CHILD_SESSION_ID}/events", json=turn_body)
        assert second.status_code == 202, second.text
        failed = await settled_status()

    assert failed["status"] == "failed"
    assert failed["error"]["code"] == "sub_agent_unresolved"
    assert len(pm.get_client_calls) == spawned, "the second turn ran the cached parent"
