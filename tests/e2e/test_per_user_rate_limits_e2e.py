"""E2E: per-user rate limits by traffic class stop one caller's flood without touching others.

One user's script can send requests as fast as the server answers them,
slowing every other user, and the same user's own web UI along with them.

Against a real ``omnigent server`` configured with
``rate_limits.per_user.automated``, a user whose SDK client floods
``GET /v1/sessions/{id}`` must get ``429`` with ``Retry-After`` and a
``rate_limited`` body naming the class once its burst is spent. Meanwhile:

1. the same user's browser requests still succeed (interactive traffic has its
   own budget), and
2. another user's SDK requests and a browser user's requests still succeed.

Runs without an LLM::

    .venv/bin/python -m pytest tests/e2e/test_per_user_rate_limits_e2e.py -v
"""

from __future__ import annotations

from collections.abc import Iterator

import httpx
import pytest
import yaml

from tests._helpers.live_server import isolated_local_server

_BURST = 5
_FLOOD_REQUESTS = 25
_BROWSER = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/131.0 Safari/537.36"
_SDK = "omnigent-client/0.25.0 python-httpx/0.28.1"


def _headers(user: str, user_agent: str) -> dict[str, str]:
    return {"X-Forwarded-Email": user, "User-Agent": user_agent}


@pytest.fixture(scope="module")
def limited_server(
    tmp_path_factory: pytest.TempPathFactory,
) -> Iterator[tuple[str, dict[str, str]]]:
    """A real server limiting automated callers, with one session per user."""
    root = tmp_path_factory.mktemp("user-limits")
    config = root / "server.yaml"
    config.write_text(
        yaml.safe_dump(
            {
                "rate_limits": {
                    "per_user": {"automated": {"requests_per_second": 1, "burst": _BURST}}
                }
            }
        )
    )
    with isolated_local_server(root / "server", extra_args=["--config", str(config)]) as base_url:
        sessions: dict[str, str] = {}
        with httpx.Client(base_url=base_url, timeout=30.0, trust_env=False) as client:
            for user in ("alice@example.com", "bob@example.com", "carol@example.com"):
                headers = _headers(user, _BROWSER)
                agents = (
                    client.get("/v1/agents", headers=headers).raise_for_status().json()["data"]
                )
                created = client.post(
                    "/v1/sessions", json={"agent_id": agents[0]["id"]}, headers=headers
                )
                created.raise_for_status()
                sessions[user] = created.json()["id"]
        yield base_url, sessions


def test_a_flooding_sdk_caller_is_limited_without_touching_others(
    limited_server: tuple[str, dict[str, str]],
) -> None:
    base_url, sessions = limited_server
    alice = sessions["alice@example.com"]
    with httpx.Client(base_url=base_url, timeout=30.0, trust_env=False) as client:
        flood = [
            client.get(f"/v1/sessions/{alice}", headers=_headers("alice@example.com", _SDK))
            for _ in range(_FLOOD_REQUESTS)
        ]
        statuses = [response.status_code for response in flood]
        limited = [response for response in flood if response.status_code == 429]
        assert limited, f"none of {_FLOOD_REQUESTS} rapid SDK requests was limited: {statuses}"
        assert statuses[:_BURST] == [200] * _BURST, statuses
        assert set(statuses) == {200, 429}, statuses

        first = limited[0]
        assert int(first.headers["retry-after"]) >= 1
        error = first.json()["error"]
        assert error["code"] == "rate_limited"
        assert error["limit"]["name"] == "automated"
        assert error["limit"]["scope"] == "user"
        assert error["limit"]["retry_after_s"] == int(first.headers["retry-after"])

        # Alice's own browser has a separate, unlimited budget.
        own_ui = client.get(
            f"/v1/sessions/{alice}", headers=_headers("alice@example.com", _BROWSER)
        )
        assert own_ui.status_code == 200
        # Other users are unaffected, including another SDK caller.
        bob = client.get(
            f"/v1/sessions/{sessions['bob@example.com']}",
            headers=_headers("bob@example.com", _BROWSER),
        )
        assert bob.status_code == 200
        carol = client.get(
            f"/v1/sessions/{sessions['carol@example.com']}",
            headers=_headers("carol@example.com", _SDK),
        )
        assert carol.status_code == 200
