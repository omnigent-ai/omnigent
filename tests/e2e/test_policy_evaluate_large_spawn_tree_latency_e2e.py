"""A policy check in a 1,000-member spawn tree costs about what it does in a small one.

Claude Code's ``PreToolUse`` hook posts every tool call to
``/v1/sessions/{id}/policies/evaluate`` and waits for the verdict before the tool
runs. Each check builds a policy engine, and the build loaded the whole spawn tree
as full rows, though the engine reads fields only from the evaluated session and
its root. In a large fan-out that made every check, and every tool call, slower in
proportion to the tree, and the build holds the GIL while it hydrates rows.

Everything runs through a real server process. A root session carries a session
cost budget that its sub-agents inherit, so every check of a sub-agent loads the
tree. The test times a sub-agent's checks, serially and with four concurrent
callers, first in a 2-member tree and then after growing it to about 1,000
members. Both are measured on the same server in the same run, so box load
cancels: the large tree's median check must stay within twice the small tree's.
"""

from __future__ import annotations

import json
import statistics
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import httpx
import pytest

from tests._helpers.live_server import isolated_local_server
from tests._helpers.native_session import create_native_session
from tests._helpers.session import create_sub_agent_sessions

# The event Claude Code's PreToolUse hook posts before a Bash call.
TOOL_CALL_EVENT = {
    "event": {
        "type": "PHASE_TOOL_CALL",
        "target": "",
        "data": {"name": "Bash", "arguments": {"command": "make test"}},
        "context": {},
    }
}
LARGE_TREE_CHILDREN = 1000
SERIAL_CHECKS = 15
CONCURRENT_CALLERS = 4
CONCURRENT_CHECKS_EACH = 6
# On main the large tree's checks take about 4x the small tree's; reading full rows
# for only the session and its root keeps them near 1x.
MAX_LATENCY_RATIO = 2.0


def _check(client: httpx.Client, session_id: str) -> float:
    """One hook-shaped check; returns its latency in milliseconds."""
    started = time.perf_counter()
    response = client.post(f"/v1/sessions/{session_id}/policies/evaluate", json=TOOL_CALL_EVENT)
    elapsed_ms = (time.perf_counter() - started) * 1000
    assert response.status_code == 200, response.text
    assert response.json()["result"] == "POLICY_ACTION_ALLOW", response.json()
    return elapsed_ms


def _latencies(base_url: str, client: httpx.Client, session_id: str) -> dict[str, float]:
    """Median serial latency, and median latency with concurrent callers."""
    _check(client, session_id)  # the first check after the tree changes can fill caches
    serial = [_check(client, session_id) for _ in range(SERIAL_CHECKS)]

    def caller(_: int) -> list[float]:
        with httpx.Client(base_url=base_url, trust_env=False, timeout=120) as own:
            return [_check(own, session_id) for _ in range(CONCURRENT_CHECKS_EACH)]

    with ThreadPoolExecutor(CONCURRENT_CALLERS) as pool:
        concurrent = [ms for batch in pool.map(caller, range(CONCURRENT_CALLERS)) for ms in batch]
    return {
        "serial_p50_ms": round(statistics.median(serial), 1),
        "concurrent_p50_ms": round(statistics.median(concurrent), 1),
    }


@pytest.mark.min_server_version("0.26.0")
def test_policy_checks_in_a_large_spawn_tree_cost_about_what_they_do_in_a_small_one(
    tmp_path: Path,
) -> None:
    with (
        isolated_local_server(tmp_path / "server") as base_url,
        httpx.Client(base_url=base_url, trust_env=False, timeout=120) as client,
    ):
        root = create_native_session(
            client, base_url, harness="claude", metadata={"title": "budgeted fan-out"}
        )
        root_id, agent_id = root["session_id"], root["agent_id"]
        budget = client.post(
            f"/v1/sessions/{root_id}/policies",
            json={
                "name": "session_cost_budget",
                "type": "python",
                "handler": "omnigent.policies.builtins.cost.cost_budget",
                "factory_params": {"max_cost_usd": 50.0},
            },
        )
        assert budget.status_code < 300, budget.text
        evaluated = create_sub_agent_sessions(
            client, agent_id=agent_id, parent_id=root_id, count=1
        )[0]

        small = _latencies(base_url, client, evaluated)

        def grow(batch: int) -> None:
            with httpx.Client(base_url=base_url, trust_env=False, timeout=120) as own:
                create_sub_agent_sessions(own, agent_id=agent_id, parent_id=root_id, count=batch)

        with ThreadPoolExecutor(8) as pool:
            list(pool.map(grow, [LARGE_TREE_CHILDREN // 8] * 8))
        large = _latencies(base_url, client, evaluated)

    print(
        json.dumps(
            {
                "tree_members": {"small": 2, "large": 2 + LARGE_TREE_CHILDREN},
                "small": small,
                "large": large,
            }
        )
    )
    problems = []
    for key in ("serial_p50_ms", "concurrent_p50_ms"):
        ratio = large[key] / small[key]
        if ratio > MAX_LATENCY_RATIO:
            problems.append(
                f"{key}: {large[key]} ms with {2 + LARGE_TREE_CHILDREN} tree members vs "
                f"{small[key]} ms with 2 ({ratio:.1f}x, limit {MAX_LATENCY_RATIO}x)"
            )
    assert not problems, "policy checks got slower with the tree:\n" + "\n".join(problems)
