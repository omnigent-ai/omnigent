"""End-to-end acceptance tests for the server-side ``allowed_harnesses`` policy.

Runs real ``omnigent server`` subprocesses configured through ``OMNIGENT_CONFIG``
and exercises every session creation boundary: JSON ``POST /v1/sessions``,
multipart bundle upload, ``harness_override`` (including ``"auto"``),
``POST /v1/sessions/{id}/fork``, and ``POST /v1/imports``.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import httpx
import yaml

from tests._helpers.live_server import isolated_local_server
from tests._helpers.session import bundle_files, post_session_bundle

_HEADERS = {"X-Forwarded-Email": "alice@example.test"}


def _agent_bundle(name: str, harness: str) -> bytes:
    """Build a minimal valid agent bundle targeting *harness*."""
    config = yaml.safe_dump(
        {
            "spec_version": 1,
            "name": name,
            "executor": {
                "type": "omnigent",
                "config": {"harness": harness},
            },
        },
        sort_keys=False,
    ).encode()
    return bundle_files({"config.yaml": config})


def _agents_by_name(client: httpx.Client) -> dict[str, str]:
    response = client.get("/v1/agents", headers=_HEADERS)
    assert response.status_code == 200, response.text
    return {agent["name"]: agent["id"] for agent in response.json()["data"]}


def _session_ids(client: httpx.Client) -> set[str]:
    response = client.get("/v1/sessions", params={"visibility": "all"}, headers=_HEADERS)
    assert response.status_code == 200, response.text
    return {session["id"] for session in response.json()["data"]}


def _error_message(response: httpx.Response) -> str:
    payload: Any = response.json()
    if isinstance(payload, dict):
        error = payload.get("error")
        if isinstance(error, dict) and isinstance(error.get("message"), str):
            return error["message"]
        if isinstance(payload.get("detail"), str):
            return payload["detail"]
    return response.text


def _write_server_config(path: Path, config: dict[str, Any]) -> Path:
    config_path = path / "config.yaml"
    config_path.write_text(yaml.safe_dump(config, sort_keys=False))
    return config_path


def test_allowed_harnesses_restricts_all_create_paths(tmp_path: Path) -> None:
    """A configured ``allowed_harnesses`` list admits listed harnesses and rejects all others."""
    config_path = _write_server_config(
        tmp_path,
        {"allowed_harnesses": ["claude-native", "codex-native"]},
    )

    with (
        isolated_local_server(
            tmp_path / "restricted-server",
            env={"OMNIGENT_CONFIG": str(config_path)},
        ) as base_url,
        httpx.Client(base_url=base_url, timeout=30.0) as client,
    ):
        agents = _agents_by_name(client)

        # 1. Allowed built-in agents succeed via JSON POST /v1/sessions.
        allowed_sessions: dict[str, str] = {}
        for agent_name in ("claude-native-ui", "codex-native-ui"):
            resp = client.post(
                "/v1/sessions",
                json={"agent_id": agents[agent_name], "title": f"allowed-{agent_name}"},
                headers=_HEADERS,
            )
            assert resp.status_code == 201, resp.text
            allowed_sessions[agent_name] = resp.json()["id"]

        # 2. Allowed multipart bundle uploads succeed.
        for harness in ("claude-native", "codex-native"):
            resp = post_session_bundle(
                client.post,
                "/v1/sessions",
                _agent_bundle(f"bundle-{harness}", harness),
                metadata={"title": f"bundle-{harness}"},
                headers=_HEADERS,
            )
            assert resp.status_code == 201, resp.text

        # 3. Allowed fork (claude-native -> codex-native) succeeds.
        allowed_fork = client.post(
            f"/v1/sessions/{allowed_sessions['claude-native-ui']}/fork",
            json={"agent_id": agents["codex-native-ui"]},
            headers=_HEADERS,
        )
        assert allowed_fork.status_code == 201, allowed_fork.text

        # 4. Allowed import (claude -> claude-native) succeeds.
        allowed_import = client.post(
            "/v1/imports",
            json={
                "source": "claude",
                "external_session_id": "ext-claude-allowed-1",
                "title": "Imported Claude session",
                "items": [
                    {
                        "type": "message",
                        "response_id": "resp-allowed-1",
                        "data": {
                            "role": "user",
                            "content": [{"type": "input_text", "text": "hello"}],
                        },
                    }
                ],
            },
            headers=_HEADERS,
        )
        assert allowed_import.status_code == 201, allowed_import.text

        sessions_before_rejections = _session_ids(client)

        # 5. Disallowed built-in agents fail with HTTP 400 and leave no session rows.
        for agent_name, expected_harness in (
            ("cursor-native-ui", "cursor-native"),
            ("antigravity-native-ui", "antigravity-native"),
            ("kimi-native-ui", "kimi-native"),
            ("devin-native-ui", "devin-native"),
            ("polly", "claude-sdk"),
        ):
            resp = client.post(
                "/v1/sessions",
                json={"agent_id": agents[agent_name], "title": f"denied-{agent_name}"},
                headers=_HEADERS,
            )
            assert resp.status_code == 400, (agent_name, resp.status_code, resp.text)
            assert expected_harness in _error_message(resp), resp.text

        # 6. Disallowed harness_override (explicit alias + auto) fails with HTTP 400.
        for override, expected_fragment in (
            ("cursor-native", "cursor-native"),
            ("claude", "claude-sdk"),
            ("auto", "auto"),
        ):
            resp = client.post(
                "/v1/sessions",
                json={
                    "agent_id": agents["polly"],
                    "harness_override": override,
                    "title": f"denied-override-{override}",
                },
                headers=_HEADERS,
            )
            assert resp.status_code == 400, (override, resp.status_code, resp.text)
            assert expected_fragment in _error_message(resp).lower(), resp.text

        # 7. Disallowed multipart bundle uploads fail with HTTP 400.
        for harness, expected_canonical in (
            ("cursor-native", "cursor-native"),
            ("claude", "claude-sdk"),
        ):
            resp = post_session_bundle(
                client.post,
                "/v1/sessions",
                _agent_bundle(f"denied-bundle-{harness}", harness),
                metadata={"title": f"denied-bundle-{harness}"},
                headers=_HEADERS,
            )
            assert resp.status_code == 400, (harness, resp.status_code, resp.text)
            assert expected_canonical in _error_message(resp), resp.text

        # 8. Disallowed fork (switching onto cursor-native) fails with HTTP 400.
        denied_fork = client.post(
            f"/v1/sessions/{allowed_sessions['claude-native-ui']}/fork",
            json={"agent_id": agents["cursor-native-ui"]},
            headers=_HEADERS,
        )
        assert denied_fork.status_code == 400, (denied_fork.status_code, denied_fork.text)
        assert "cursor-native" in _error_message(denied_fork), denied_fork.text

        # 9. Disallowed import (kimi -> kimi-native) fails with HTTP 400.
        denied_import = client.post(
            "/v1/imports",
            json={
                "source": "kimi",
                "external_session_id": "ext-kimi-denied-1",
                "title": "Imported Kimi session",
                "items": [
                    {
                        "type": "message",
                        "response_id": "resp-denied-1",
                        "data": {
                            "role": "user",
                            "content": [{"type": "input_text", "text": "hello"}],
                        },
                    }
                ],
            },
            headers=_HEADERS,
        )
        assert denied_import.status_code == 400, (denied_import.status_code, denied_import.text)
        assert "kimi-native" in _error_message(denied_import), denied_import.text

        # None of the rejected creates persisted a session.
        assert _session_ids(client) == sessions_before_rejections


def test_empty_allowed_harnesses_fails_closed(tmp_path: Path) -> None:
    """An explicit empty ``allowed_harnesses: []`` refuses every harness."""
    config_path = _write_server_config(tmp_path, {"allowed_harnesses": []})

    with (
        isolated_local_server(
            tmp_path / "empty-allowlist-server",
            env={"OMNIGENT_CONFIG": str(config_path)},
        ) as base_url,
        httpx.Client(base_url=base_url, timeout=30.0) as client,
    ):
        agents = _agents_by_name(client)
        for agent_name in ("claude-native-ui", "codex-native-ui"):
            resp = client.post(
                "/v1/sessions",
                json={"agent_id": agents[agent_name], "title": f"blocked-{agent_name}"},
                headers=_HEADERS,
            )
            assert resp.status_code == 400, (agent_name, resp.status_code, resp.text)
        assert _session_ids(client) == set()


def test_unset_allowed_harnesses_keeps_all_harnesses_unrestricted(tmp_path: Path) -> None:
    """Default deployments with no ``allowed_harnesses`` stay unchanged."""
    config_path = _write_server_config(tmp_path, {})

    with (
        isolated_local_server(
            tmp_path / "unrestricted-server",
            env={"OMNIGENT_CONFIG": str(config_path)},
        ) as base_url,
        httpx.Client(base_url=base_url, timeout=30.0) as client,
    ):
        agents = _agents_by_name(client)
        for agent_name in ("claude-native-ui", "cursor-native-ui", "polly"):
            resp = client.post(
                "/v1/sessions",
                json={"agent_id": agents[agent_name], "title": f"open-{agent_name}"},
                headers=_HEADERS,
            )
            assert resp.status_code == 201, (agent_name, resp.status_code, resp.text)

        bundle_resp = post_session_bundle(
            client.post,
            "/v1/sessions",
            _agent_bundle("open-bundle-cursor", "cursor-native"),
            metadata={"title": "open-bundle-cursor"},
            headers=_HEADERS,
        )
        assert bundle_resp.status_code == 201, bundle_resp.text
