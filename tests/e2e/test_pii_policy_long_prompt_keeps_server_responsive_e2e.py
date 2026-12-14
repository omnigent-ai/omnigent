"""E2E: the PII policy scans a long prompt without freezing the server.

A Claude Code session with the built-in ``deny_pii_in_llm_request`` policy attached
checks each prompt before Claude Code sends it on: its ``UserPromptSubmit`` hook posts
the prompt to ``/v1/sessions/{id}/policies/evaluate`` as a ``PHASE_REQUEST`` event, and
the server runs the policy on it. Pasted logs, encoded data and generated identifiers
can make a prompt of hundreds of kilobytes.

The policy's email regex retried its local part from every word boundary in a long run
of local-part characters with no "@" after it, so its work grew with the square of the
run's length: about 2.5 s for 100 KB of dash-joined tokens. The server runs the policy
on a worker thread, but one regex search is one C call that holds the GIL throughout,
so the event loop could not run and every request on the server waited it out.

The test runs a real server process. It attaches the policy to a Claude Code session
through the session-policy API, confirms the policy denies a short prompt carrying an
email address, then posts a 200 KB prompt of dash-joined tokens, with no "@" and no PII,
through the same hook-shaped request while a probe calls ``/health`` back to back.
The prompt is allowed, and every ``/health`` call that overlapped the check must finish
within 1 s; if the check fits between two probe calls, it must itself finish within 1 s.
The check's own latency is asserted only in the CPU lane.

Run with::

    uv run --no-sync pytest tests/e2e/test_pii_policy_long_prompt_keeps_server_responsive_e2e.py -v
"""

from __future__ import annotations

import json
import time
from pathlib import Path

import httpx

from omnigent.native.native_policy_hook import hook_payload_to_evaluation_request
from tests._helpers.cpu_budget import cpu_budgets_enabled
from tests._helpers.live_server import isolated_local_server
from tests._helpers.loop_responsiveness import ResponsivenessProbe, assert_responsive, rest_probe
from tests._helpers.native_session import create_native_session

# A prompt of dash-joined tokens: no "@", so no email, and nothing else the policy flags.
_LONG_PROMPT = "-".join(["abc123"] * 29_260)  # ~200 KB
# Every /health call that overlapped the check must finish within this.
_MAX_HEALTH_LATENCY_S = 1.0
# CPU lane only: the check itself.
_MAX_CHECK_LATENCY_S = 1.0


def _check_prompt(client: httpx.Client, session_id: str, prompt: str) -> dict[str, object]:
    """Post *prompt* as the Claude Code ``UserPromptSubmit`` hook does; return the verdict."""
    body = hook_payload_to_evaluation_request(
        "UserPromptSubmit", {"hook_event_name": "UserPromptSubmit", "prompt": prompt}
    )
    assert body is not None
    response = client.post(f"/v1/sessions/{session_id}/policies/evaluate", json=body)
    assert response.status_code == 200, response.text
    return response.json()


def test_pii_policy_scan_of_a_long_prompt_keeps_the_server_responsive(tmp_path: Path) -> None:
    with (
        isolated_local_server(tmp_path / "server") as base_url,
        httpx.Client(base_url=base_url, trust_env=False, timeout=120) as client,
    ):
        session_id = create_native_session(
            client, base_url, harness="claude", metadata={"title": "PII-guarded session"}
        )["session_id"]
        attached = client.post(
            f"/v1/sessions/{session_id}/policies",
            json={
                "name": "pii_guard",
                "type": "python",
                "handler": "omnigent.policies.builtins.safety.deny_pii_in_llm_request",
            },
        )
        assert attached.status_code < 300, attached.text

        # The control: the attached policy runs on this route and catches an email.
        control = _check_prompt(client, session_id, "please email alice@example.com the logs")
        assert control["result"] == "POLICY_ACTION_DENY", control

        with (
            rest_probe(base_url, "/health") as call,
            ResponsivenessProbe(call, interval_s=0.05) as probe,
        ):
            probe.wait_for_samples(5)
            started = probe.mark()
            check_started = time.perf_counter()
            verdict = _check_prompt(client, session_id, _LONG_PROMPT)
            check_s = time.perf_counter() - check_started
            window = probe.window(started, probe.mark(), label="PII check of a 200 KB prompt")

    print(json.dumps({"check_s": round(check_s, 3), "health": window.as_dict()}))
    assert verdict["result"] == "POLICY_ACTION_ALLOW", verdict
    if window.samples:
        assert_responsive(window, max_latency_s=_MAX_HEALTH_LATENCY_S, min_samples=1)
    else:
        # The check fit between two probe calls, so it held the loop no longer than it took.
        assert check_s <= _MAX_HEALTH_LATENCY_S, (
            f"no /health call overlapped the check, which took {check_s:.2f} s "
            f"(limit {_MAX_HEALTH_LATENCY_S} s)"
        )
    if cpu_budgets_enabled():
        assert check_s < _MAX_CHECK_LATENCY_S, (
            f"the PII check of a {len(_LONG_PROMPT) // 1024} KB prompt took {check_s:.2f} s "
            f"(limit {_MAX_CHECK_LATENCY_S} s)"
        )
