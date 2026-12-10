"""A default session GET must not hydrate every spawn-tree member to sum its cost.

``GET /v1/sessions/{id}`` (``include_usage=true`` by default) shows the
session's cost including every sub-agent below it. The sum needs each
member's id, parent and ``session_usage`` only; listing the tree as full rows
instead hydrates every member's row, labels and metadata blobs on each poll.

A real server holds a parent with 100 sub-agents (90 children, 10
grandchildren, a tenth archived) created through the sessions API, each with
realistic usage, labels and an inference snapshot. The test polls the default
GET and, in the same interleaved batches, the same GET with
``include_usage=false``. It asserts on the ratio of the server's CPU time per
request (``/proc`` utime+stime over every thread and child, idle netted out),
so the budget doesn't depend on the runner's speed. Measured on a 32-core
Linux box: about 3.6x when the roll-up lists full rows, about 1.45x when the
store reads ids, parents and usage alone. Every response must carry the cost
and per-model usage summed from the seed::

    .venv/bin/python -m pytest tests/e2e/test_session_usage_rollup_server_cpu_e2e.py -v -s
"""

from __future__ import annotations

import json
import os
import statistics
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
import pytest
from sqlalchemy import update

from omnigent.db.db_models import SqlConversationMetadata, current_workspace_id
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from tests._helpers.live_server import isolated_local_server
from tests._helpers.native_session import create_native_session

pytestmark = pytest.mark.skipif(
    not sys.platform.startswith("linux"),
    reason="reads /proc/<pid>/stat for the server's CPU time",
)

# Tree shape: the parent, 90 children and 10 grandchildren under the first
# child, so the parent's subtree holds 100 sub-agents. Every tenth sub-agent
# is archived; archived sessions still spent money and stay in the sum.
_CHILDREN = 90
_GRANDCHILDREN = 10
_ARCHIVE_EVERY = 10
_MODELS = ("model-alpha", "model-beta")

# Warmup requests per kind, then batches of interleaved measured windows.
_WARMUP_CALLS = 10
_BATCHES = 7
_CALLS_PER_WINDOW = 40

# Budget for default-GET CPU over include_usage=false CPU, median of the batches.
_MAX_ROLLUP_CPU_RATIO = 2.2
# Batches whose idle-corrected CPU isn't positive are re-measured, at most this often.
_MAX_INVALID_BATCHES = 3

_PID_FILE_ENV = "ROLLUP_CPU_TEST_PID_FILE"
_BOOTSTRAP = (
    "import os\n"
    f"with open(os.environ[{_PID_FILE_ENV!r}], 'w') as pid_file:\n"
    "    pid_file.write(str(os.getpid()))\n"
    "from omnigent.cli import main\n"
    "\n"
    "main()\n"
)
_CLK_TCK = os.sysconf("SC_CLK_TCK") if hasattr(os, "sysconf") else 100


def _stat_fields(path: Path) -> list[str]:
    """Fields of a ``/proc/.../stat`` file after the command name, from field 3 on."""
    stat = path.read_text()
    return stat[stat.rindex(")") + 2 :].split()


def _live_descendants(pid: int) -> list[int]:
    """Every live process below *pid*."""
    parents: dict[int, int] = {}
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        try:
            parents[int(entry.name)] = int(_stat_fields(entry / "stat")[1])
        except (OSError, ValueError, IndexError):
            continue
    found: list[int] = []
    frontier = [pid]
    while frontier:
        current = frontier.pop()
        children = [child for child, parent in parents.items() if parent == current]
        found.extend(children)
        frontier.extend(children)
    return found


def _server_cpu_s(pid: int) -> float:
    """
    CPU seconds the server has used: all its threads, reaped children and live children.

    :param pid: The server process id.
    """
    fields = _stat_fields(Path(f"/proc/{pid}/stat"))
    # utime, stime, cutime, cstime (fields 14-17).
    ticks = sum(int(value) for value in fields[11:15])
    for child in _live_descendants(pid):
        try:
            child_fields = _stat_fields(Path(f"/proc/{child}/stat"))
        except OSError:
            continue
        ticks += int(child_fields[11]) + int(child_fields[12])
    return ticks / _CLK_TCK


def _thread_cpu_s(pid: int) -> dict[str, float]:
    """The server's CPU seconds split into its event-loop thread and every other thread."""
    split = {"loop": 0.0, "other": 0.0}
    for task in Path(f"/proc/{pid}/task").iterdir():
        try:
            fields = _stat_fields(task / "stat")
        except OSError:
            continue
        seconds = (int(fields[11]) + int(fields[12])) / _CLK_TCK
        split["loop" if task.name == str(pid) else "other"] += seconds
    return split


@dataclass
class _Window:
    """One measured run of identical requests."""

    calls: int
    cpu_s: float
    wall_s: float
    latencies_s: list[float]
    threads_s: dict[str, float]
    idle_cpu_s: float = 0.0
    idle_wall_s: float = 0.0

    @property
    def net_cpu_ms_per_call(self) -> float:
        """Server CPU per request, less what the idle server used over as long a time."""
        idle_rate = self.idle_cpu_s / self.idle_wall_s if self.idle_wall_s else 0.0
        return (self.cpu_s - idle_rate * self.wall_s) / self.calls * 1000


def _cpu_ratio(default: _Window, slim: _Window) -> float | None:
    """
    A batch's default-GET over ``include_usage=false`` CPU ratio, or ``None`` if it's unusable.

    Netting out idle CPU can leave a sample at or below zero when the idle
    window over-estimates the server's background work. Dividing by such a
    sample gives a meaningless ratio, a negative one that would pass the
    budget, or no ratio at all, so the batch is measured again instead.
    """
    default_ms, slim_ms = default.net_cpu_ms_per_call, slim.net_cpu_ms_per_call
    if default_ms <= 0 or slim_ms <= 0:
        return None
    return default_ms / slim_ms


@dataclass
class _Seeded:
    """The tree the test built, and the usage the parent's GET must show."""

    parent_id: str
    member_ids: list[str]
    archived_ids: list[str]
    expected_cost: float
    expected_by_model: dict[str, dict[str, Any]] = field(default_factory=dict)


def _member_usage(index: int) -> dict[str, Any]:
    """
    The usage a tree member records, as a harness reports it.

    Costs are multiples of 1/64 USD, which binary floats hold exactly, so the
    expected sum does not depend on the order members are summed in.
    """
    cost = (index + 1) / 64
    tokens = {
        "input_tokens": 1000 + index,
        "output_tokens": 200 + index,
        "total_tokens": 1700 + 2 * index,
        "cache_read_input_tokens": 400,
        "cache_creation_input_tokens": 100,
    }
    return {
        **tokens,
        "total_cost_usd": cost,
        "policy_cost_usd": cost * 2,
        "by_model": {_MODELS[index % len(_MODELS)]: {**tokens, "total_cost_usd": cost}},
    }


def _inference_snapshot(index: int) -> str:
    """An inference snapshot shaped like one a gateway-backed session saves (about 6 KB)."""
    model_ids = [f"gateway-model-{model}" for model in range(40)]
    return json.dumps(
        {
            "version": 1,
            "target_id": "sandbox:default",
            "configuration_revision": f"config-revision-{index}",
            "harness": "claude-native",
            "owner_id": "local",
            "runtime_config": {
                "providers": {
                    "gateway": {
                        "kind": "gateway",
                        "openai": {
                            "base_url": "https://gateway.example/v1",
                            "api_key_ref": "env:GATEWAY_KEY",
                        },
                    }
                },
                "inference": {
                    "harnesses": {
                        "claude-native": {
                            "provider": "gateway",
                            "default_model": model_ids[0],
                            "model_allowlist": model_ids,
                        }
                    }
                },
            },
            "model_discovery": {"mode": "static"},
            "connections": {},
            "catalog": {
                "status": "ready",
                "configured": True,
                "configuration_revision": f"config-revision-{index}",
                "provider_label": "gateway",
                "default_model": model_ids[0],
                "models": [
                    {
                        "id": model_id,
                        "label": f"Gateway model {model}",
                        "provider": "gateway",
                        "context_window": 200_000,
                        "max_output_tokens": 64_000,
                    }
                    for model, model_id in enumerate(model_ids)
                ],
            },
        }
    )


def _seed_tree(client: httpx.Client, base_url: str, db_path: Path) -> _Seeded:
    """
    Build the parent's spawn tree through the sessions API, then record each member's usage.

    Usage and inference snapshots are written through the store into the
    server's database, as the server's own usage flush and session create
    would leave them.
    """
    parent = create_native_session(
        client,
        base_url,
        harness="claude",
        metadata={"title": "fan-out parent", "labels": {"team": "cpu", "purpose": "rollup"}},
    )
    parent_id, agent_id = parent["session_id"], parent["agent_id"]
    items = [
        {
            "type": "external_conversation_item",
            "data": {
                "item_type": "message",
                "item_data": {
                    "type": "message",
                    "role": "user" if k % 2 == 0 else "assistant",
                    "content": [
                        {
                            "type": "input_text" if k % 2 == 0 else "output_text",
                            "text": f"step {k} of the fan-out " * 20,
                        }
                    ],
                    **({} if k % 2 == 0 else {"agent": "claude-native-ui"}),
                },
                "source_id": f"rollup-cpu-item-{k}",
            },
        }
        for k in range(6)
    ]
    response = client.post(f"/v1/sessions/{parent_id}/events", json=items)
    assert response.status_code in (200, 202), response.text

    def create_child(under: str, n: int) -> str:
        response = client.post(
            "/v1/sessions",
            json={
                "agent_id": agent_id,
                "parent_session_id": under,
                "labels": {"team": "cpu", "worker": f"worker-{n}", "batch": str(n % 7)},
            },
        )
        assert response.status_code == 201, response.text
        return response.json()["id"]

    children = [create_child(parent_id, n) for n in range(_CHILDREN)]
    grandchildren = [create_child(children[0], _CHILDREN + n) for n in range(_GRANDCHILDREN)]
    descendants = children + grandchildren
    archived = descendants[::_ARCHIVE_EVERY]
    for session_id in archived:
        response = client.patch(f"/v1/sessions/{session_id}", json={"archived": True})
        assert response.status_code == 200, response.text

    members = [parent_id, *descendants]
    store = SqlAlchemyConversationStore(f"sqlite:///{db_path}")
    expected_by_model: dict[str, dict[str, Any]] = {}
    for index, member in enumerate(members):
        usage = _member_usage(index)
        store.set_session_usage(member, usage)
        for model, bucket in usage["by_model"].items():
            totals = expected_by_model.setdefault(model, {})
            for key, value in bucket.items():
                totals[key] = totals.get(key, 0) + value
    # The parent keeps no snapshot, so its own GET doesn't recheck a provider
    # catalog; the roll-up decodes every sub-agent's.
    with store._session_immediate("seed_inference_snapshots") as session:
        for index, member in enumerate(members[1:], start=1):
            session.execute(
                update(SqlConversationMetadata)
                .where(
                    SqlConversationMetadata.workspace_id == current_workspace_id(),
                    SqlConversationMetadata.id == member,
                )
                .values(inference_snapshot=_inference_snapshot(index))
            )
    return _Seeded(
        parent_id=parent_id,
        member_ids=members,
        archived_ids=archived,
        expected_cost=sum(_member_usage(index)["total_cost_usd"] for index in range(len(members))),
        expected_by_model=expected_by_model,
    )


def _check_snapshot(body: dict[str, Any], seeded: _Seeded, *, with_usage: bool) -> None:
    """The parent's GET body: the seeded parent, its items, and the tree's summed usage."""
    assert body["id"] == seeded.parent_id
    assert body.get("parent_session_id") is None
    assert body["labels"]["team"] == "cpu"
    assert len(body["items"]) >= 6
    if not with_usage:
        return
    assert body["total_cost_usd"] == seeded.expected_cost
    usage_by_model = {
        model: {key: value for key, value in bucket.items() if value is not None}
        for model, bucket in (body.get("usage_by_model") or {}).items()
    }
    assert usage_by_model == seeded.expected_by_model


def _run_window(
    client: httpx.Client, pid: int, path: str, seeded: _Seeded, *, with_usage: bool
) -> _Window:
    """Send ``_CALLS_PER_WINDOW`` identical GETs, checking each, and measure the server."""
    latencies: list[float] = []
    threads_before = _thread_cpu_s(pid)
    cpu_before = _server_cpu_s(pid)
    started = time.perf_counter()
    for _ in range(_CALLS_PER_WINDOW):
        sent = time.perf_counter()
        response = client.get(path)
        latencies.append(time.perf_counter() - sent)
        assert response.status_code == 200, response.text
        _check_snapshot(response.json(), seeded, with_usage=with_usage)
    wall = time.perf_counter() - started
    cpu = _server_cpu_s(pid) - cpu_before
    threads_after = _thread_cpu_s(pid)
    return _Window(
        calls=_CALLS_PER_WINDOW,
        cpu_s=cpu,
        wall_s=wall,
        latencies_s=latencies,
        threads_s={name: threads_after[name] - threads_before[name] for name in threads_after},
    )


def _idle(pid: int, seconds: float) -> tuple[float, float]:
    """The server's CPU seconds over *seconds* with no requests, and the wall time it took."""
    cpu_before = _server_cpu_s(pid)
    started = time.perf_counter()
    time.sleep(seconds)
    return _server_cpu_s(pid) - cpu_before, time.perf_counter() - started


def _percentile(values: list[float], fraction: float) -> float:
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, round(fraction * (len(ordered) - 1)))]


def test_default_session_get_rollup_cpu_stays_flat_on_a_100_member_tree(tmp_path: Path) -> None:
    pid_file = tmp_path / "server.pid"
    server_dir = tmp_path / "server"
    with (
        isolated_local_server(
            server_dir, bootstrap=_BOOTSTRAP, env={_PID_FILE_ENV: str(pid_file)}
        ) as base_url,
        httpx.Client(base_url=base_url, trust_env=False, timeout=60) as client,
    ):
        pid = int(pid_file.read_text())
        seeded = _seed_tree(client, base_url, server_dir / "chat.db")
        default_path = f"/v1/sessions/{seeded.parent_id}"
        slim_path = f"{default_path}?include_usage=false"

        for _ in range(_WARMUP_CALLS):
            for path in (default_path, slim_path):
                response = client.get(path)
                assert response.status_code == 200, response.text
        _check_snapshot(client.get(default_path).json(), seeded, with_usage=True)

        batches: list[dict[str, Any]] = []
        rejected: list[dict[str, Any]] = []
        defaults: list[_Window] = []
        slims: list[_Window] = []
        attempt = 0
        while len(batches) < _BATCHES:
            order = [(default_path, True), (slim_path, False)]
            if attempt % 2:
                order.reverse()
            windows = {
                with_usage: _run_window(client, pid, path, seeded, with_usage=with_usage)
                for path, with_usage in order
            }
            idle_cpu, idle_wall = _idle(pid, sum(window.wall_s for window in windows.values()))
            for window in windows.values():
                window.idle_cpu_s, window.idle_wall_s = idle_cpu, idle_wall
            default, slim = windows[True], windows[False]
            batch_ratio = _cpu_ratio(default, slim)
            row = {
                "batch": attempt,
                "loadavg_1m": os.getloadavg()[0],
                "default_cpu_ms": round(default.net_cpu_ms_per_call, 3),
                "slim_cpu_ms": round(slim.net_cpu_ms_per_call, 3),
                "ratio": None if batch_ratio is None else round(batch_ratio, 3),
                "default_threads_ms": {
                    name: round(seconds / default.calls * 1000, 3)
                    for name, seconds in default.threads_s.items()
                },
                "idle_cpu_ms_per_s": round(idle_cpu / idle_wall * 1000, 3),
            }
            attempt += 1
            if batch_ratio is None:
                rejected.append(row)
                if len(rejected) > _MAX_INVALID_BATCHES:
                    pytest.fail(
                        f"{len(rejected)} batches had a server CPU sample at or below zero after "
                        f"netting out idle CPU, so no ratio could be measured: {rejected}"
                    )
                continue
            defaults.append(default)
            slims.append(slim)
            batches.append(row)

    ratio = statistics.median(row["ratio"] for row in batches)
    default_latencies = [latency for window in defaults for latency in window.latencies_s]
    slim_latencies = [latency for window in slims for latency in window.latencies_s]
    summary = {
        "members": len(seeded.member_ids),
        "archived": len(seeded.archived_ids),
        "ratio_median": round(ratio, 3),
        "default_cpu_ms_median": round(
            statistics.median(window.net_cpu_ms_per_call for window in defaults), 3
        ),
        "slim_cpu_ms_median": round(
            statistics.median(window.net_cpu_ms_per_call for window in slims), 3
        ),
        "default_latency_ms": {
            "p50": round(_percentile(default_latencies, 0.5) * 1000, 2),
            "p95": round(_percentile(default_latencies, 0.95) * 1000, 2),
        },
        "slim_latency_ms": {
            "p50": round(_percentile(slim_latencies, 0.5) * 1000, 2),
            "p95": round(_percentile(slim_latencies, 0.95) * 1000, 2),
        },
        "default_rps": round(
            sum(window.calls for window in defaults) / sum(window.wall_s for window in defaults), 2
        ),
        "batches": batches,
        "rejected_batches": rejected,
    }
    print(f"SESSION_ROLLUP_CPU {json.dumps(summary)}")
    assert ratio <= _MAX_ROLLUP_CPU_RATIO, (
        f"a default GET of a session with {len(seeded.member_ids) - 1} sub-agents cost "
        f"{ratio:.2f}x the server CPU of the same GET without the usage roll-up "
        f"(budget {_MAX_ROLLUP_CPU_RATIO}x): "
        f"{summary['default_cpu_ms_median']} ms vs {summary['slim_cpu_ms_median']} ms per "
        "request. The roll-up needs only each member's id, parent and usage; listing full "
        f"rows hydrates every member's labels and metadata blobs on each poll. {summary}"
    )


def test_batches_whose_idle_corrected_cpu_is_not_positive_are_rejected() -> None:
    """A sample netted to zero or below yields no ratio, so it can't pass the budget."""

    def window(cpu_s: float, idle_cpu_s: float) -> _Window:
        return _Window(
            calls=40,
            cpu_s=cpu_s,
            wall_s=1.0,
            latencies_s=[],
            threads_s={},
            idle_cpu_s=idle_cpu_s,
            idle_wall_s=1.0,
        )

    # Idle at 0.2 CPU-s/s: the reference nets to -2.5 ms/call, or exactly 0.
    assert _cpu_ratio(window(0.5, 0.2), window(0.1, 0.2)) is None
    assert _cpu_ratio(window(0.5, 0.2), window(0.2, 0.2)) is None
    assert _cpu_ratio(window(0.1, 0.2), window(0.5, 0.2)) is None
    assert _cpu_ratio(window(0.5, 0.1), window(0.3, 0.1)) == pytest.approx(2.0)
