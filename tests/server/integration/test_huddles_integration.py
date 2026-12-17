"""End-to-end integration tests for Multi-AI Huddles over the real FastAPI app & stores.

Covers:
1. ``disabled -> enabled -> disabled -> re-enabled`` full HTTP lifecycle & data consistency
2. Forum ``N = 1`` dissolution into a 100% regular session over HTTP
3. Competition parallel execution, 3rd competitor addition, and Pick Winner over HTTP
4. Debate D1 -> D2 -> Judge cadence and Call Verdict over HTTP
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi import FastAPI

from omnigent.runtime.agent_cache import AgentCache
from omnigent.server.app import _ensure_default_native_agents
from omnigent.server.feature_flags import FEATURES_ENV_VAR, resolve_feature_flags
from omnigent.server.huddles import executor as executor_module
from omnigent.server.huddles.orchestrator import HuddleCoordinator, TurnOutcome
from omnigent.server.routes import sessions as sessions_module
from omnigent.stores.artifact_store.local import LocalArtifactStore
from omnigent.stores.conversation_store import HUDDLE_LABEL_KEY, HUDDLE_LABEL_KEYS


def _seed_native_agents(app: FastAPI, tmp_path: Path) -> None:
    """Seed the built-in native agents a roster binds, as server startup does."""
    artifact_store = LocalArtifactStore(str(tmp_path / "artifacts"))
    _ensure_default_native_agents(
        app.state.agent_store,
        artifact_store,
        AgentCache(artifact_store=artifact_store, cache_dir=tmp_path / "cache"),
    )


@pytest.fixture(autouse=True)
def _native_agents(app: FastAPI, tmp_path: Path) -> None:
    _seed_native_agents(app, tmp_path)


class ControllableHuddleExecutor:
    """In-process deterministic executor swapped onto ``app.state.huddle_coordinator``."""

    def __init__(
        self,
        handler: Callable[[str, str, Callable[[str], None]], Any],
    ) -> None:
        self._handler = handler
        self.calls: list[tuple[str, str]] = []
        self.cancelled: list[str] = []
        self.created_dirs: list[str] = []
        self.acting_user_ids: list[str | None] = []

    async def prepare_directory(self, host_id: str | None, directory_path: str) -> str:
        self.created_dirs.append(directory_path)
        Path(directory_path).mkdir(parents=True, exist_ok=True)
        return directory_path

    async def execute_turn(
        self,
        child_session_id: str,
        prompt: str,
        *,
        on_delta: Callable[[str], None],
        on_awaiting_input: Callable[[bool], None] | None = None,
        acting_user_id: str | None = None,
    ) -> TurnOutcome:
        self.calls.append((child_session_id, prompt))
        self.acting_user_ids.append(acting_user_id)
        res = self._handler(child_session_id, prompt, on_delta)
        if asyncio.iscoroutine(res):
            res = await res
        text = str(res)
        on_delta(text)
        return TurnOutcome(text=text, child_item_id=f"item_{len(self.calls)}")

    async def cancel_turn(
        self,
        child_session_id: str,
        *,
        acting_user_id: str | None = None,
    ) -> None:
        self.cancelled.append(child_session_id)


async def _wait_huddle_settled(
    client: httpx.AsyncClient,
    coordinator: HuddleCoordinator,
    huddle_id: str,
    target_statuses: set[str],
    *,
    timeout_s: float = 3.0,
) -> dict[str, Any]:
    deadline = asyncio.get_running_loop().time() + timeout_s
    while asyncio.get_running_loop().time() < deadline:
        resp = await client.get(
            f"/v1/sessions/{huddle_id}",
            params={
                "include_items": "true",
                "include_liveness": "false",
                "include_live_status": "false",
            },
        )
        if resp.status_code == 200:
            payload = resp.json()
            huddle = payload.get("huddle")
            if (
                isinstance(huddle, dict)
                and huddle.get("status") in target_statuses
                and not coordinator.is_running_in_memory(huddle_id)
            ):
                return payload
        await asyncio.sleep(0.01)
    raise AssertionError(f"Timed out waiting for huddle {huddle_id} -> {target_statuses}")


def _set_huddles_flag(app: FastAPI, enabled: bool) -> None:
    app.state.feature_flags = resolve_feature_flags(
        {FEATURES_ENV_VAR: "huddles" if enabled else "-huddles"}
    )


@pytest.mark.asyncio
async def test_disabled_enabled_disabled_reenabled_full_http_consistency(
    app: FastAPI,
    client: httpx.AsyncClient,
) -> None:
    """Verify full ``OFF -> ON -> OFF -> ON`` flag transitions leave zero data corruption."""
    coordinator: HuddleCoordinator = app.state.huddle_coordinator
    turn_count = 0

    def forum_handler(child_id: str, prompt: str, on_delta: Callable[[str], None]) -> str:
        nonlocal turn_count
        turn_count += 1
        if turn_count <= 2:
            return f"Forum insight #{turn_count}"
        return "[PASS]"

    coordinator._executor = ControllableHuddleExecutor(forum_handler)

    # ── Phase A: Flag starts OFF ──────────────────────────────────────────
    _set_huddles_flag(app, False)
    info_off = await client.get("/v1/info")
    assert info_off.status_code == 200
    assert info_off.json().get("features", {}).get("huddles") is False

    denied = await client.post(
        "/v1/huddles",
        json={
            "mode": "forum",
            "prompt": "Should fail while disabled",
            "participants": [
                {"harness": "claude-native", "model": "claude-opus-4-7"},
                {"harness": "codex-native", "model": "gpt-5-codex"},
            ],
        },
    )
    assert denied.status_code == 404

    # ── Phase B: Enable Flag LIVE (no restart) ────────────────────────────
    _set_huddles_flag(app, True)
    info_on = await client.get("/v1/info")
    assert info_on.status_code == 200
    assert info_on.json().get("features", {}).get("huddles") is True

    created_resp = await client.post(
        "/v1/huddles",
        json={
            "mode": "forum",
            "prompt": "Review caching strategy",
            "participants": [
                {
                    "harness": "claude-native",
                    "model": "claude-opus-4-7",
                    "display_name": "Agent One",
                },
                {"harness": "codex-native", "model": "gpt-5-codex", "display_name": "Agent Two"},
            ],
        },
    )
    assert created_resp.status_code == 201, created_resp.text
    huddle_id = created_resp.json()["id"]

    settled = await _wait_huddle_settled(client, coordinator, huddle_id, {"converged"})
    assert settled["huddle"]["status"] == "converged"
    child_ids = [p["child_session_id"] for p in settled["huddle"]["participants"]]
    assert len(child_ids) == 2

    # Sidebar expand_huddles=true returns parent AND both children visibly in order!
    listed_on = await client.get("/v1/sessions", params={"expand_huddles": "true"})
    assert listed_on.status_code == 200
    listed_ids_on = [row["id"] for row in listed_on.json()["data"]]
    assert huddle_id in listed_ids_on
    # The row's status comes from the huddle state; no status label is stored.
    listed_parent = next(row for row in listed_on.json()["data"] if row["id"] == huddle_id)
    assert listed_parent["labels"]["omnigent.huddle.status"] == "converged"
    assert "omnigent.huddle.status" not in settled["labels"]
    assert child_ids[0] in listed_ids_on
    assert child_ids[1] in listed_ids_on

    # One agent can be paused and resumed on its own.
    first_participant = settled["huddle"]["participants"][0]["id"]
    for paused in (True, False):
        toggled = await client.patch(
            f"/v1/huddles/{huddle_id}/participants/{first_participant}", json={"paused": paused}
        )
        assert toggled.status_code == 200, toggled.text
        assert toggled.json()["huddle"]["participants"][0]["paused"] is paused

    # Forging huddle labels via PATCH /v1/sessions/{id} is rejected.
    forge_resp = await client.patch(
        f"/v1/sessions/{huddle_id}",
        json={"labels": {HUDDLE_LABEL_KEY: "0"}},
    )
    assert forge_resp.status_code == 400

    # ── Phase C: Disable Flag LIVE again ──────────────────────────────────
    _set_huddles_flag(app, False)

    # /v1/huddles endpoints are unavailable again.
    pause_off = await client.post(f"/v1/huddles/{huddle_id}/pause")
    assert pause_off.status_code == 404

    # Regular session listing omits child sessions when flag is OFF.
    listed_off = await client.get("/v1/sessions", params={"expand_huddles": "true"})
    assert listed_off.status_code == 200
    listed_ids_off = [row["id"] for row in listed_off.json()["data"]]
    assert huddle_id in listed_ids_off
    assert child_ids[0] not in listed_ids_off
    assert child_ids[1] not in listed_ids_off

    # Reading the existing huddle parent still succeeds cleanly (huddle=None, items intact).
    read_off = await client.get(
        f"/v1/sessions/{huddle_id}",
        params={
            "include_items": "true",
            "include_liveness": "false",
            "include_live_status": "false",
        },
    )
    assert read_off.status_code == 200
    read_off_body = read_off.json()
    assert read_off_body["huddle"] is None
    assert len(read_off_body["items"]) >= 5  # 1 user + 2 responses + 2 passes

    # Direct single-agent message dispatch onto a huddle parent is STILL blocked with 409!
    direct_send = await client.post(
        f"/v1/sessions/{huddle_id}/events",
        json={
            "type": "message",
            "data": {
                "role": "user",
                "content": [{"type": "input_text", "text": "Try to corrupt parent"}],
                "user_authored": True,
            },
        },
    )
    assert direct_send.status_code == 409

    # Forking a huddle while OFF produces a clean standalone session with zero huddle labels.
    fork_resp = await client.post(f"/v1/sessions/{huddle_id}/fork", json={"title": "Clean Fork"})
    assert fork_resp.status_code == 201, fork_resp.text
    fork_body = fork_resp.json()
    assert fork_body["huddle"] is None
    assert not (set(fork_body["labels"]) & HUDDLE_LABEL_KEYS)

    # Delete one child session while flag is OFF.
    del_child = await client.delete(f"/v1/sessions/{child_ids[1]}")
    assert del_child.status_code in (200, 204)

    # ── Phase D: Re-enable Flag LIVE ──────────────────────────────────────
    _set_huddles_flag(app, True)
    read_back_on = await client.get(
        f"/v1/sessions/{huddle_id}",
        params={
            "include_items": "true",
            "include_liveness": "false",
            "include_live_status": "false",
        },
    )
    assert read_back_on.status_code == 200
    # The participant whose session was deleted is gone from the roster.
    reconciled_participants = read_back_on.json()["huddle"]["participants"]
    assert [p["child_session_id"] for p in reconciled_participants] == [child_ids[0]]

    # Deleting the parent huddle while OFF cascades to remaining child with zero orphans.
    _set_huddles_flag(app, False)
    del_parent = await client.delete(f"/v1/sessions/{huddle_id}")
    assert del_parent.status_code in (200, 204)
    assert (await client.get(f"/v1/sessions/{huddle_id}")).status_code == 404
    assert (await client.get(f"/v1/sessions/{child_ids[0]}")).status_code == 404


@pytest.mark.asyncio
async def test_forum_n_equals_1_dissolution_full_http_parity(
    app: FastAPI,
    client: httpx.AsyncClient,
) -> None:
    """Reducing a Forum to 1 agent dissolves it into a 100% standard regular session."""
    coordinator: HuddleCoordinator = app.state.huddle_coordinator
    coordinator._executor = ControllableHuddleExecutor(lambda _cid, _p, _cb: "[PASS]")
    _set_huddles_flag(app, True)

    created = await client.post(
        "/v1/huddles",
        json={
            "mode": "forum",
            "title": "Architecture Sync",
            "prompt": "Initial check",
            "participants": [
                {"harness": "claude-native", "model": "claude-opus-4-7", "display_name": "Keeper"},
                {"harness": "codex-native", "model": "gpt-5-codex", "display_name": "Removed"},
            ],
        },
    )
    assert created.status_code == 201
    huddle_id = created.json()["id"]
    settled = await _wait_huddle_settled(client, coordinator, huddle_id, {"converged"})
    keeper = settled["huddle"]["participants"][0]
    removed = settled["huddle"]["participants"][1]

    dissolve_resp = await client.patch(
        f"/v1/huddles/{huddle_id}/config",
        json={
            "participants": [
                {
                    "id": keeper["id"],
                    "harness": keeper["harness"],
                    "model": keeper["model"],
                    "display_name": keeper["display_name"],
                    "order": 0,
                }
            ]
        },
    )
    assert dissolve_resp.status_code == 200, dissolve_resp.text
    dissolve_body = dissolve_resp.json()
    assert dissolve_body["dissolved"] is True
    survivor_id = dissolve_body["session_id"]
    assert survivor_id == keeper["child_session_id"]

    # Parent wrapper & removed peer are completely deleted.
    assert (await client.get(f"/v1/sessions/{huddle_id}")).status_code == 404
    assert (await client.get(f"/v1/sessions/{removed['child_session_id']}")).status_code == 404

    # Survivor is 100% identical to a regular top-level session even after toggling Huddles OFF.
    _set_huddles_flag(app, False)
    survivor_resp = await client.get(
        f"/v1/sessions/{survivor_id}",
        params={
            "include_items": "false",
            "include_liveness": "false",
            "include_live_status": "false",
        },
    )
    assert survivor_resp.status_code == 200
    survivor = survivor_resp.json()
    assert survivor["kind"] == "default"
    assert survivor["parent_session_id"] is None
    assert survivor["root_conversation_id"] == survivor_id
    assert survivor["title"] == "Architecture Sync"
    assert survivor["huddle"] is None
    assert not (set(survivor["labels"]) & HUDDLE_LABEL_KEYS)


@pytest.mark.asyncio
async def test_competition_and_debate_http_end_to_end(
    app: FastAPI,
    client: httpx.AsyncClient,
    tmp_path: Path,
) -> None:
    """Exercise Competition (subdirs + 3rd competitor + Pick Winner) and Debate (Call Verdict)."""
    coordinator: HuddleCoordinator = app.state.huddle_coordinator
    _set_huddles_flag(app, True)

    # ── Competition ──────────────────────────────────────────────────────
    comp_workspace = tmp_path / "comp_repo"
    comp_workspace.mkdir()
    comp_exec = ControllableHuddleExecutor(
        lambda cid, prompt, _cb: (
            f"Candidate from {cid}" if "Round 1: your turn" in prompt else "[PASS]"
        )
    )
    coordinator._executor = comp_exec

    comp_created = await client.post(
        "/v1/huddles",
        json={
            "mode": "competition",
            "prompt": "Write a lock-free queue",
            "workspace": str(comp_workspace),
            "participants": [
                {"harness": "claude-native", "model": "claude-opus-4-7", "display_name": "Alpha"},
                {"harness": "codex-native", "model": "gpt-5-codex", "display_name": "Beta"},
            ],
        },
    )
    assert comp_created.status_code == 201
    comp_id = comp_created.json()["id"]
    comp_settled = await _wait_huddle_settled(client, coordinator, comp_id, {"converged"})
    assert len(comp_exec.created_dirs) == 2
    assert comp_settled["huddle"]["current_round"] == 2
    # The parent reports its participants' combined usage.
    assert comp_settled["huddle"]["usage"]["input_tokens"] == 0

    # A harness with no built-in agent needs an explicit agent; nothing is created.
    rejected = await client.post(
        "/v1/huddles",
        json={
            "mode": "forum",
            "prompt": "Should be rejected",
            "participants": [
                {"harness": "claude-native", "model": "claude-opus-4-7"},
                {"harness": "no-such-harness", "model": "x"},
            ],
        },
    )
    assert rejected.status_code == 400, rejected.text
    listed = await client.get("/v1/sessions")
    assert [row["id"] for row in listed.json()["data"]] == [comp_id]

    p1, _p2 = comp_settled["huddle"]["participants"]
    winner_resp = await client.post(
        f"/v1/huddles/{comp_id}/winner",
        json={"participant_id": p1["id"]},
    )
    assert winner_resp.status_code == 200
    assert winner_resp.json() == {
        "winner_participant_id": p1["id"],
        "child_session_id": p1["child_session_id"],
    }

    # ── Debate ───────────────────────────────────────────────────────────
    started = asyncio.Event()
    blocker = asyncio.Event()

    async def debate_handler(cid: str, prompt: str, _cb: Callable[[str], None]) -> str:
        if "Final Verdict is requested" in prompt:
            return "[VERDICT]\nDebater 1 presented stronger evidence."
        started.set()
        await blocker.wait()
        return "Blocked"

    coordinator._executor = ControllableHuddleExecutor(debate_handler)
    debate_created = await client.post(
        "/v1/huddles",
        json={
            "mode": "debate",
            "prompt": "Monolith vs microservices",
            "participants": [
                {
                    "harness": "claude-native",
                    "model": "claude-opus-4-7",
                    "role": "debater",
                    "stance": "Pro monolith",
                },
                {
                    "harness": "codex-native",
                    "model": "gpt-5-codex",
                    "role": "debater",
                    "stance": "Pro microservices",
                },
                {
                    "harness": "claude-native",
                    "model": "claude-sonnet-4-6",
                    "role": "judge",
                },
            ],
        },
    )
    assert debate_created.status_code == 201
    debate_id = debate_created.json()["id"]
    await asyncio.wait_for(started.wait(), timeout=2.0)

    verdict_resp = await client.post(f"/v1/huddles/{debate_id}/verdict")
    assert verdict_resp.status_code == 200
    # The request returns at once; the Judge's turn runs in the background.
    assert verdict_resp.json()["huddle"]["status"] == "running"
    await _wait_huddle_settled(client, coordinator, debate_id, {"verdict_reached"})


@pytest.mark.asyncio
async def test_huddle_routes_authenticate_and_act_as_the_caller(
    auth_app: FastAPI,
    auth_client: httpx.AsyncClient,
    tmp_path: Path,
) -> None:
    """With auth on, the creator owns the huddle, turns run as them, and strangers are refused."""
    _seed_native_agents(auth_app, tmp_path)
    _set_huddles_flag(auth_app, True)
    coordinator: HuddleCoordinator = auth_app.state.huddle_coordinator
    executor = ControllableHuddleExecutor(lambda _cid, _p, _cb: "[PASS]")
    coordinator._executor = executor
    alice = {"X-Forwarded-Email": "alice@example.com"}
    bob = {"X-Forwarded-Email": "bob@example.com"}
    body = {
        "mode": "forum",
        "prompt": "Review caching strategy",
        "participants": [
            {"harness": "claude-native", "model": "claude-opus-4-7"},
            {"harness": "codex-native", "model": "gpt-5-codex"},
        ],
    }

    created = await auth_client.post("/v1/huddles", json=body, headers=alice)
    assert created.status_code == 201, created.text
    huddle_id = created.json()["id"]
    for _ in range(300):
        if not coordinator.is_running_in_memory(huddle_id):
            break
        await asyncio.sleep(0.01)
    assert executor.acting_user_ids == ["alice@example.com", "alice@example.com"]

    owned = await auth_client.get(f"/v1/sessions/{huddle_id}", headers=alice)
    assert owned.status_code == 200
    assert owned.json()["huddle"]["status"] == "converged"

    assert (
        await auth_client.post(f"/v1/huddles/{huddle_id}/pause", headers=alice)
    ).status_code == 200
    for path in ("pause", "resume", "verdict"):
        refused = await auth_client.post(f"/v1/huddles/{huddle_id}/{path}", headers=bob)
        assert refused.status_code == 404, path


@pytest.mark.asyncio
async def test_participant_turn_end_goes_to_the_huddle_loop(
    app: FastAPI,
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A terminal participant's confirmed turn end reaches the huddle, and only that."""

    async def runner_accepts(*_args: Any, **_kwargs: Any) -> Any:
        """The participant's own runner takes the status it reported."""
        return sessions_module._RunnerForwardResult(status_code=202, body="")

    monkeypatch.setattr(sessions_module, "_forward_session_change_to_runner", runner_accepts)
    coordinator: HuddleCoordinator = app.state.huddle_coordinator
    executor = ControllableHuddleExecutor(lambda _cid, _p, _cb: "[PASS]")
    ended: list[tuple[str, str, str | None]] = []
    executor.turn_ended = lambda *signal: ended.append(signal)  # type: ignore[attr-defined]
    coordinator._executor = executor
    _set_huddles_flag(app, True)

    created = await client.post(
        "/v1/huddles",
        json={
            "mode": "forum",
            "prompt": "Initial check",
            "participants": [
                {"harness": "claude-native", "model": "claude-opus-4-7"},
                {"harness": "codex-native", "model": "gpt-5-codex"},
            ],
        },
    )
    assert created.status_code == 201, created.text
    huddle_id = created.json()["id"]
    settled = await _wait_huddle_settled(client, coordinator, huddle_id, {"converged"})
    claude_child = settled["huddle"]["participants"][0]["child_session_id"]

    async def report(data: dict[str, Any]) -> None:
        resp = await client.post(
            f"/v1/sessions/{claude_child}/events",
            json={"type": "external_session_status", "data": data},
        )
        assert resp.status_code < 300, resp.text

    # Claude Code shows idle at every lull; only a confirmed completion ends the turn.
    await report({"status": "running"})
    await report({"status": "idle"})
    assert ended == []
    await report({"status": "idle", "turn_completed": True})
    assert [(child, outcome) for child, outcome, _ in ended] == [(claude_child, "completed")]

    # The huddle records the turn itself, so the parent gets no sub-agent link.
    parent = await client.get(f"/v1/sessions/{huddle_id}", params={"include_items": "true"})
    assert all(item["type"] == "message" for item in parent.json()["items"])


@pytest.mark.asyncio
async def test_debate_records_every_terminal_agents_full_reply(
    app: FastAPI,
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Regression: a turn was closed at the agent's first lull, before it had
    answered, so the debate recorded "(empty response)" for slow agents.

    Runs the production executor against the real status, delta and transcript
    handlers; only the terminal agents themselves are played by the test.
    """

    async def runner_accepts(*_args: Any, **_kwargs: Any) -> Any:
        return sessions_module._RunnerForwardResult(status_code=202, body="")

    monkeypatch.setattr(sessions_module, "_forward_session_change_to_runner", runner_accepts)
    # The agents below answer long after the short wait for a late transcript
    # write, as real ones do; a turn closed early finds no reply.
    monkeypatch.setattr(executor_module, "_FINAL_TEXT_RETRY_DELAY_S", 0.01)
    coordinator: HuddleCoordinator = app.state.huddle_coordinator
    _set_huddles_flag(app, True)

    streamed: dict[tuple[str, int], str] = {}
    publish_delta = coordinator._publish_delta

    def record_delta(huddle_id: str, participant_id: str, round_number: int, delta: str) -> None:
        turn = (participant_id, round_number)
        streamed[turn] = streamed.get(turn, "") + delta
        publish_delta(huddle_id, participant_id, round_number, delta)

    monkeypatch.setattr(coordinator, "_publish_delta", record_delta)

    harness_of: dict[str, str] = {}
    turns: dict[str, int] = {}
    agents: set[asyncio.Task[None]] = set()

    async def report(session_id: str, event_type: str, data: dict[str, Any]) -> None:
        resp = await client.post(
            f"/v1/sessions/{session_id}/events", json={"type": event_type, "data": data}
        )
        assert resp.status_code < 300, resp.text

    async def terminal_agent(session_id: str, prompt: str) -> None:
        """One turn as a Claude Code or Codex terminal reports it."""
        harness = harness_of.setdefault(
            session_id, "codex-native" if "(codex-native /" in prompt else "claude-native"
        )
        turn = turns[session_id] = turns.get(session_id, 0) + 1
        turn_id = f"turn_{session_id[:6]}_{turn}"
        if "the Judge's turn" in prompt:
            reply = "[VERDICT]\nThe first debater wins." if turn == 2 else f"Judge note {turn}"
        else:
            reply = f"{harness} argument {turn}"
        await report(
            session_id, "external_session_status", {"status": "running", "response_id": turn_id}
        )
        # Only the opening words are out when the terminal first goes quiet.
        await report(
            session_id,
            "external_output_text_delta",
            {"delta": reply[:6], "message_id": turn_id, "index": 0},
        )
        if harness == "claude-native":
            # Claude Code reads idle at every lull, long before it has answered.
            await report(
                session_id, "external_session_status", {"status": "idle", "response_id": turn_id}
            )
        await asyncio.sleep(0.3)
        await report(
            session_id,
            "external_output_text_delta",
            {"delta": reply[6:], "message_id": turn_id, "index": 1},
        )
        await report(
            session_id,
            "external_assistant_message",
            {"agent": harness, "text": reply, "response_id": turn_id},
        )
        finished: dict[str, Any] = {"status": "idle", "response_id": turn_id}
        if harness == "claude-native":
            finished["turn_completed"] = True
        await report(session_id, "external_session_status", finished)

    async def dispatch(
        _request: Any, session_id: str, body: Any, *, acting_user_id: str | None = None
    ) -> dict[str, bool]:
        if body.type == "message":
            agent = asyncio.ensure_future(
                terminal_agent(session_id, body.data["content"][0]["text"])
            )
            agents.add(agent)
            agent.add_done_callback(agents.discard)
        return {"queued": True}

    monkeypatch.setattr(app.state, "session_event_dispatch", dispatch)

    created = await client.post(
        "/v1/huddles",
        json={
            "mode": "debate",
            "prompt": "Tabs or spaces?",
            "participants": [
                {"harness": "claude-native", "display_name": "Pro", "role": "debater"},
                {"harness": "codex-native", "display_name": "Con", "role": "debater"},
                {"harness": "claude-native", "display_name": "Judge", "role": "judge"},
            ],
        },
    )
    assert created.status_code == 201, created.text
    huddle_id = created.json()["id"]
    settled = await _wait_huddle_settled(
        client, coordinator, huddle_id, {"verdict_reached", "failed"}, timeout_s=20.0
    )
    assert settled["huddle"]["status"] == "verdict_reached", settled["huddle"]["last_error"]

    spoken = [
        (item["data"]["huddle_meta"]["display_name"], item["data"]["content"][0]["text"])
        for item in settled["items"]
        if item["type"] == "message" and item["data"].get("huddle_meta")
    ]
    assert spoken == [
        ("Pro", "claude-native argument 1"),
        ("Con", "codex-native argument 1"),
        ("Judge", "Judge note 1"),
        ("Pro", "claude-native argument 2"),
        ("Con", "codex-native argument 2"),
        ("Judge", "The first debater wins."),
    ]
    # Every turn's text was also streamed to the huddle while the agent spoke.
    names = {p["id"]: p["display_name"] for p in settled["huddle"]["participants"]}
    assert {(names[pid], rnd): text for (pid, rnd), text in streamed.items()} == {
        ("Pro", 1): "claude-native argument 1",
        ("Con", 1): "codex-native argument 1",
        ("Judge", 1): "Judge note 1",
        ("Pro", 2): "claude-native argument 2",
        ("Con", 2): "codex-native argument 2",
        ("Judge", 2): "[VERDICT]\nThe first debater wins.",
    }
