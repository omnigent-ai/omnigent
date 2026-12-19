"""E2E: polling a 1,000-session project's list doesn't hold up the server's other requests.

Scripts and dashboards poll ``GET /v1/sessions?limit=1000&project=<name>`` every few hundred
milliseconds. Each poll builds a list item for every session, dumps it to a dict and encodes the
page. If that runs on the server's event loop, every other request and socket message on that
server waits for it, on every poll. Its short-lived objects also pile up across the whole page,
so the garbage collector promotes them and runs full collections more often.

The server is real and runs on SQLite. The test files 1,000 sessions into one project through the
API, each with a dozen labels as Factory and native sessions carry. Then it polls the project's
list at 2.6 requests per second, the rate a production script used, while a separate process GETs
``/health`` back to back. For each poll it takes the slowest ``/health`` call that overlapped
the poll, as a fraction of the poll's own latency: how much of the time spent building the
page every other request had to wait as well. Some waiting is unavoidable, because the page is
built by Python threads that share one interpreter lock. A page built on the event loop makes
other requests wait through the whole build. Both sides of the ratio scale with machine speed,
so the bound holds on slower runners. The bound was set from calibration runs before the proof
runs and isn't retuned per run.

The test also checks the page itself: 1,000 rows of the project's sessions with their labels,
encoded exactly as FastAPI's ``JSONResponse`` encodes a body.

No turn runs, so no LLM credentials are used:
    uv run --no-sync pytest tests/e2e/test_session_list_poll_keeps_server_responsive_e2e.py \\
        --llm-api-key=unused -v -s
"""

from __future__ import annotations

import json
import statistics
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import httpx

from tests._helpers.live_server import isolated_local_server
from tests._helpers.loop_responsiveness import ProbeSample, out_of_process_probe
from tests._helpers.session import bundle_files, post_session_bundle

SESSIONS = 1000
POLLS = 40
POLL_RPS = 2.6
PROJECT = "busy-project"
# The production script's query; ``visibility=all`` is the default it relied on.
LIST_QUERY = {"limit": SESSIONS, "project": PROJECT, "visibility": "all"}
# Factory and native sessions carry about this many labels.
LABELS = {
    "team.component": "session-list",
    "team.owner": "platform-runtime",
    "factory.project": "omni-event-loop",
    "factory.role": "server-engineer",
    "factory.stage": "in-review",
    "repo.name": "omnigent-ai/omnigent",
    "repo.base": "main",
    "priority": "p1",
    "triage.state": "accepted",
    "client.kind": "script",
}
CREATE_IN_FLIGHT = 8
# Calibration before the proof runs: the median over polls of (slowest overlapping /health) /
# (poll latency) was 0.32-0.34 on main and 0.14-0.15 with the list built off the event loop on a
# 32-core host, 0.27-0.35 and 0.13-0.21 pinned to 2 cores, and 0.29-0.33 and 0.07-0.14 on CI
# runners (6 runs each).
MAX_HOLD_RATIO = 0.24
_AGENT_YAML = b"""name: list_poll_agent
prompt: You are a helpful assistant.
executor:
  harness: openai-agents
  model: gpt-4o-mini
"""


def _labels(index: int) -> dict[str, str]:
    return {**LABELS, "factory.ticket": f"T-{index:04d}", "repo.branch": f"perf/list-{index:04d}"}


def _seed_project(client: httpx.Client) -> tuple[str, str]:
    """File SESSIONS sessions of one agent into a new project; return (project id, agent id)."""
    created = client.post("/v1/projects", json={"name": PROJECT})
    assert created.status_code in (200, 201), created.text
    project_id = created.json()["id"]
    first = post_session_bundle(
        client.post,
        "/v1/sessions",
        bundle_files({"list_poll_agent.yaml": _AGENT_YAML}),
        metadata={"project_id": project_id, "title": "Session 0000", "labels": _labels(0)},
    )
    assert first.status_code == 201, first.text
    agent_id = client.get(f"/v1/sessions/{first.json()['session_id']}").json()["agent_id"]

    def create(index: int) -> None:
        response = client.post(
            "/v1/sessions",
            json={
                "agent_id": agent_id,
                "project_id": project_id,
                "title": f"Session {index:04d}",
                "labels": _labels(index),
            },
        )
        assert response.status_code == 201, response.text

    with ThreadPoolExecutor(CREATE_IN_FLIGHT) as pool:
        list(pool.map(create, range(1, SESSIONS)))
    return project_id, agent_id


def _poll(client: httpx.Client) -> list[tuple[float, float, httpx.Response]]:
    """GET the project's list at POLL_RPS without waiting on earlier responses' pace."""
    polls = []
    start = time.monotonic()
    for index in range(POLLS):
        due = start + index / POLL_RPS
        time.sleep(max(0.0, due - time.monotonic()))
        sent = time.monotonic()
        response = client.get("/v1/sessions", params=LIST_QUERY)
        polls.append((sent, time.monotonic() - sent, response))
    return polls


def _hold(sent: float, latency: float, samples: list[ProbeSample]) -> float:
    """The slowest /health call in flight at any time during one poll."""
    end = sent + latency
    return max(
        (
            sample.latency_s
            for sample in samples
            if sample.started <= end and sample.finished >= sent
        ),
        default=0.0,
    )


def test_polling_a_thousand_session_project_list_keeps_other_requests_responsive(
    tmp_path: Path,
) -> None:
    with (
        isolated_local_server(tmp_path / "server") as base_url,
        httpx.Client(base_url=base_url, trust_env=False, timeout=120.0) as client,
    ):
        project_id, agent_id = _seed_project(client)
        warm = client.get("/v1/sessions", params=LIST_QUERY)
        assert warm.status_code == 200, warm.text
        with out_of_process_probe(
            f"{base_url}/health", tmp_path / "health.jsonl", interval_s=0.01
        ) as samples:
            polls = _poll(client)

    # The page: every session of the project, with its labels, encoded as JSONResponse does.
    for _, _, response in polls:
        assert response.status_code == 200, response.text
        page = response.json()
        assert response.content == json.dumps(
            page, ensure_ascii=False, allow_nan=False, indent=None, separators=(",", ":")
        ).encode("utf-8")
        rows = page["data"]
        assert len(rows) == SESSIONS, len(rows)
        assert {row["project_id"] for row in rows} == {project_id}
        assert {row["agent_id"] for row in rows} == {agent_id}
        assert {row["title"] for row in rows} == {f"Session {i:04d}" for i in range(SESSIONS)}
        index = int(rows[0]["title"].split()[-1])
        assert {k: rows[0]["labels"][k] for k in _labels(index)} == _labels(index)
        assert rows[0]["agent_name"] == "list_poll_agent"
        assert rows[0]["harness"] == "openai-agents"
        assert page["has_more"] is False

    assert samples, "the /health probe recorded no calls"
    assert not [s for s in samples if s.error], [s.error for s in samples if s.error][:5]
    holds = [_hold(sent, latency, samples) for sent, latency, _ in polls]
    ratios = [hold / latency for hold, (_, latency, _) in zip(holds, polls, strict=True)]
    summary = {
        "polls": len(polls),
        "poll_ms_p50": round(statistics.median(latency for _, latency, _ in polls) * 1000, 1),
        "hold_ms_p50": round(statistics.median(holds) * 1000, 1),
        "hold_ms_max": round(max(holds) * 1000, 1),
        "hold_ratio_p50": round(statistics.median(ratios), 3),
        "health_calls": len(samples),
    }
    print(json.dumps(summary))
    assert summary["hold_ratio_p50"] <= MAX_HOLD_RATIO, (
        f"while each 1,000-row list poll was built, /health waited for a median "
        f"{summary['hold_ratio_p50']:.0%} of the poll's own latency (limit {MAX_HOLD_RATIO:.0%}): "
        f"{summary}"
    )
