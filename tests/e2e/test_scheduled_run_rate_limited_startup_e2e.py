"""E2E: an automation fired while its runner's connection is rate limited still runs.

A real server with ``serving_capacity`` on, a real host daemon and the runners
it launches, with the mock LLM behind them. The host and runners reach the
server through an in-test proxy, which answers runner tunnel upgrades with 429
and ``Retry-After`` for 60 s, as a rate limiter in front of the server would.
The host tunnel stays up.

"Run now" during the limit can't start a runner until the limit lifts. The run
never started, so nothing can execute twice: it must be deferred and start once
the limit lifts, not be recorded as a failed launch and dropped. The task keeps
the default of no retries.

Run::

    uv run --no-sync pytest tests/e2e/test_scheduled_run_rate_limited_startup_e2e.py -v
"""

from __future__ import annotations

import time
import uuid
from pathlib import Path
from urllib.parse import urlparse

import httpx
import pytest

from tests._helpers.host import isolated_host
from tests._helpers.live_server import isolated_local_server
from tests._helpers.polling import poll_until
from tests._helpers.runner_tunnel_limiter import RunnerTunnelLimiter
from tests.e2e.conftest import lookup_agent_id, upload_agent

_LIMIT_S = 60.0
# How long the occurrence may take to start once the limit lifts.
_START_AFTER_LIMIT_S = 150.0
_UNFINISHED = {"pending", "scheduled", "starting", "running", "queued"}
# The serving-capacity behaviors this deployment opts into, deferred starts among them.
_SERVER_ENV = {"OMNIGENT_FEATURES": "serving_capacity"}


def _write_agent(tmp_path: Path) -> Path:
    """An openai-agents agent the host's runners serve from the mock LLM."""
    agent_dir = tmp_path / "rate-limited-automation-agent"
    agent_dir.mkdir()
    (agent_dir / "rate-limited-automation-agent.yaml").write_text(
        "name: rate-limited-automation-agent\n"
        "executor:\n"
        "  harness: openai-agents\n"
        "  model: gpt-5.4\n"
        "prompt: You are a terse test assistant.\n"
    )
    return agent_dir


def _runs(client: httpx.Client, task_id: str) -> list[dict]:
    response = client.get(f"/v1/scheduled-tasks/{task_id}/runs", params={"limit": 50})
    response.raise_for_status()
    return response.json()["runs"]


@pytest.mark.timeout(420)
def test_automation_fired_during_runner_rate_limit_runs_once_the_limit_lifts(
    tmp_path: Path, mock_llm_server_url: str
) -> None:
    with (
        isolated_local_server(tmp_path / "server", env=_SERVER_ENV) as base_url,
        httpx.Client(base_url=base_url, timeout=60.0, trust_env=False) as http_client,
    ):
        parsed = urlparse(base_url)
        assert parsed.hostname is not None and parsed.port is not None
        proxy = RunnerTunnelLimiter(parsed.hostname, parsed.port)
        try:
            _run_through_a_runner_rate_limit(http_client, proxy, tmp_path, mock_llm_server_url)
        finally:
            proxy.close()


def _run_through_a_runner_rate_limit(
    http_client: httpx.Client, proxy: RunnerTunnelLimiter, tmp_path: Path, mock_llm_url: str
) -> None:
    with isolated_host(
        tmp_path / "host",
        proxy.url,
        env={"OPENAI_BASE_URL": f"{mock_llm_url}/v1", "OPENAI_API_KEY": "mock-key"},
        ready=lambda host: host.wait_online(http_client, timeout=90),
    ) as host:
        agent_id = lookup_agent_id(http_client, upload_agent(http_client, _write_agent(tmp_path)))
        (tmp_path / "workspace").mkdir()
        created = http_client.post(
            "/v1/scheduled-tasks",
            json={
                "name": f"rate-limited-{uuid.uuid4().hex[:8]}",
                "prompt": "automation run: say hello",
                # Due once a year, so only "Run now" fires it during the test.
                "rrule": "FREQ=YEARLY;BYMONTH=1;BYMONTHDAY=1;BYHOUR=0;BYMINUTE=0",
                "agent_id": agent_id,
                "host_id": host.host_id,
                "workspace": str(tmp_path / "workspace"),
            },
        )
        assert created.status_code == 200, created.text
        task_id = created.json()["id"]

        # Positive control: the automation runs through the proxy without a limit.
        http_client.post(f"/v1/scheduled-tasks/{task_id}/run").raise_for_status()
        poll_until(lambda: _runs(http_client, task_id)[0]["status"] == "succeeded", timeout_s=180)
        baseline_ids = {run["id"] for run in _runs(http_client, task_id)}

        proxy.limit_runner_tunnels(_LIMIT_S)
        lifted_at = time.monotonic() + _LIMIT_S
        http_client.post(f"/v1/scheduled-tasks/{task_id}/run").raise_for_status()

        def new_attempts() -> list[dict]:
            return [run for run in _runs(http_client, task_id) if run["id"] not in baseline_ids]

        attempts: list[dict] = []
        deadline = lifted_at + _START_AFTER_LIMIT_S
        while time.monotonic() < deadline:
            attempts = new_attempts()
            settled = attempts and not any(run["status"] in _UNFINISHED for run in attempts)
            if settled and any(run["status"] == "succeeded" for run in attempts):
                break
            # Once the limit is long gone, an occurrence with no attempt left to run is lost.
            if settled and time.monotonic() > lifted_at + 30:
                break
            time.sleep(2)
        summary = [
            {key: run.get(key) for key in ("status", "error_code", "retry_attempt")}
            for run in attempts
        ]
        print(f"throttled upgrades {proxy.throttled_upgrades}; attempts newest first: {summary}")

        assert proxy.throttled_upgrades > 0, "the runner never tried its tunnel during the limit"
        assert any(run["status"] == "failed" for run in attempts), (
            f"the limit never stopped a startup, so the scenario didn't run: {summary}"
        )
        assert any(run["status"] == "succeeded" for run in attempts), (
            "the automation fired during the runner rate limit never ran after the limit "
            f"lifted: {summary}"
        )
        # It ran once, and every attempt before it failed as rate limited, never having started.
        assert [run["status"] for run in attempts].count("succeeded") == 1, summary
        failed = [run for run in attempts if run["status"] == "failed"]
        assert all(run["error_code"] == "rate_limited" for run in failed), summary
