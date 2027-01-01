"""Real runner registration must not scan every recent handoff on the server."""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from tests._helpers.polling import poll_until
from tests._helpers.server_runner import server_runner

_REPO = Path(__file__).resolve().parents[2]

# Observe timestamp checks in the real connect callback, leaving its implementation intact.
_SERVER_BOOTSTRAP = """
import json
import os
import time
from pathlib import Path

from omnigent.server import shutdown_state

checks = 0

class ObservedTimestamp(float):
    def __rsub__(self, other):
        global checks
        checks += 1
        return other - float(self)

original_clear = shutdown_state.clear_runner_handoff

def observed_clear(runner_id):
    global checks
    now = time.monotonic()
    shutdown_state._handed_off["runner-expired"] = (
        ObservedTimestamp(now - shutdown_state.SHUTDOWN_WINDOW_S), "rebalance"
    )
    for index in range(4096):
        shutdown_state._handed_off[f"runner-unrelated-{index}"] = (
            ObservedTimestamp(now), "rebalance"
        )
    shutdown_state._handed_off[runner_id] = (now, "rebalance")
    checks = 0
    original_clear(runner_id)
    report = {
        "runner_id": runner_id,
        "timestamp_checks": checks,
        "remaining": len(shutdown_state._handed_off),
        "cleared": shutdown_state.runner_handoff_reason(runner_id) is None,
        "expired_removed": "runner-expired" not in shutdown_state._handed_off,
        "fresh_reason": shutdown_state.runner_handoff_reason("runner-unrelated-0"),
    }
    path = Path(os.environ["E2E_HANDOFF_REPORT"])
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(report))
    temporary.replace(path)

shutdown_state.clear_runner_handoff = observed_clear

from omnigent.cli import main
main()
"""


@pytest.mark.timeout(120)
def test_runner_registration_prunes_only_expired_handoffs(tmp_path: Path) -> None:
    report_path = tmp_path / "handoff-report.json"
    with server_runner(
        tmp_path / "stack",
        server_bootstrap=_SERVER_BOOTSTRAP,
        server_cwd=_REPO,
        server_env={
            "E2E_HANDOFF_REPORT": str(report_path),
            "OMNIGENT_SKIP_WEB_UI": "true",
        },
        poll_interval=0.1,
    ) as stack:
        stack.start_runner(cwd=_REPO)
        poll_until(report_path.exists, timeout_s=10)
        report = json.loads(report_path.read_text())
        with httpx.Client(base_url=stack.base_url, trust_env=False) as client:
            response = client.get(f"/v1/runners/{stack.runner_id}/status")
            response.raise_for_status()
            assert response.json()["online"] is True
        assert report["runner_id"] == stack.runner_id
        assert report["cleared"] and report["expired_removed"]
        assert report["remaining"] == 4096
        assert report["fresh_reason"] == "rebalance"
        print(f"HANDOFF REGISTRATION: {json.dumps(report, sort_keys=True)}")
        assert report["timestamp_checks"] <= 2, report
