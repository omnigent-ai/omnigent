"""Synthetic CLI protocols and host-local login isolation."""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from omnigent.host import usage_limits as usage
from omnigent.onboarding.harness_accounts import probe_harness_account


@pytest.mark.parametrize("provider", ["claude", "codex"])
async def test_usage_protocol_never_starts_a_turn(
    provider: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    script = tmp_path / "cli.py"
    script.write_text("""
import json, sys
for line in sys.stdin:
    message = json.loads(line)
    with open(__file__ + ".requests", "a") as output:
        output.write(line)
    if "request" in message:
        body = {"rate_limits_available": True, "rate_limits": {
            "five_hour": {"utilization": 0.5, "resets_at": "2030-01-01T00:00:00Z"},
            "model_scoped": [{"display_name": "Opus", "utilization": 90},
                             {"display_name": "private", "utilization": 25}]}}
        reply = {"type": "control_response", "response": {
            "request_id": message["request_id"], "subtype": "success", "response": body}}
    elif "id" in message:
        reply = {"id": message["id"], "result": {"private": "redact", "rateLimitsByLimitId": {
            "codex": {"primary": {"windowDurationMins": 10080, "usedPercent": 89},
                      "secondary": {"usedPercent": True},
                      "individualLimit": {"remainingPercent": 27}}}}}
    else:
        continue
    print(json.dumps(reply), flush=True)
""")
    if provider == "claude":
        assert "--no-session-persistence" in usage.CLAUDE_PROBE_ARGS
        monkeypatch.setattr(usage, "CLAUDE_PROBE_ARGS", (str(script),))
        assert await usage.probe_claude(sys.executable) == [
            {"window_minutes": 300, "used_percent": 0.5, "resets_at": 1893456000},
            {"model": "Opus", "window_minutes": 10080, "used_percent": 90},
        ]
    else:
        monkeypatch.setattr(usage, "CODEX_PROBE_ARGS", (str(script),))
        assert await usage.probe_codex((sys.executable,)) == [
            {"window_minutes": 10080, "used_percent": 89},
            {"window_minutes": 43200, "used_percent": 73},
        ]
    requests = [
        json.loads(line) for line in (tmp_path / "cli.py.requests").read_text().splitlines()
    ]
    if provider == "claude":
        assert [item["request"]["subtype"] for item in requests] == ["initialize", "get_usage"]
        assert all(item["type"] == "control_request" for item in requests)
    else:
        assert [item["method"] for item in requests] == [
            "initialize",
            "initialized",
            "account/rateLimits/read",
        ]


async def test_codex_usage_follows_account_wrapper_and_arguments(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    monkeypatch.delenv("CODEX_API_KEY", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    (tmp_path / "auth.json").touch()
    wrapper = tmp_path / "wrapper.py"
    wrapper.write_text("""
import json, os, sys
assert sys.argv[1:3] == ["--home", os.environ["CODEX_HOME"]]
assert sys.argv[-1] == "app-server"
for line in sys.stdin:
    message = json.loads(line)
    if "id" not in message:
        continue
    result = {}
    if message["method"] == "account/read":
        result = {"account": {"type": "chatgpt", "email": "one@example.test"}}
    elif message["method"] == "account/rateLimits/read":
        result = {"rateLimits": {"primary": {"usedPercent": int(sys.argv[3])}}}
    print(json.dumps({"id": message["id"], "result": result}), flush=True)
""")
    profile = "27"
    monkeypatch.setattr(
        "omnigent.harnesses.codex_native.app_server._configured_app_server_command",
        lambda: (sys.executable, str(wrapper), "--home", str(tmp_path), profile),
    )

    async def identify(provider: str):
        return await asyncio.to_thread(probe_harness_account, provider, local_usage=True)

    cache = usage.UsageCache(identify)
    first = await cache.read("codex")
    assert first and first.windows == [{"used_percent": 27}]
    # A different wrapper profile can share the email and plan.
    profile = "83"
    second = await cache.read("codex")
    assert second and second.windows == [{"used_percent": 83}]


async def test_timeout_reaps_cli(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(usage, "CODEX_PROBE_SECONDS", 0.2)
    monkeypatch.setattr(usage, "CODEX_PROBE_ARGS", ("-c", "import time; time.sleep(60)"))
    spawn = usage._spawn
    processes = []

    async def capture(*args):
        process = await spawn(*args)
        processes.append(process)
        return process

    monkeypatch.setattr(usage, "_spawn", capture)
    with pytest.raises(TimeoutError):
        await usage.probe_codex((sys.executable,))
    assert processes[0].returncode is not None


@pytest.mark.parametrize("provider", ["claude", "codex"])
async def test_usage_cache_tracks_current_login(
    provider: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for key in (
        "CODEX_API_KEY",
        "OPENAI_API_KEY",
        "ANTHROPIC_API_KEY",
        "ANTHROPIC_AUTH_TOKEN",
        "CLAUDE_CODE_OAUTH_TOKEN",
        "CLAUDE_SECURESTORAGE_CONFIG_DIR",
        "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC",
    ):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("CODEX_HOME" if provider == "codex" else "CLAUDE_CONFIG_DIR", str(tmp_path))
    auth = tmp_path / ("auth.json" if provider == "codex" else ".credentials.json")
    auth.touch()
    account = {
        "kind": "chatgpt" if provider == "codex" else "subscription",
        "email": "one@example.test",
    }
    identity = AsyncMock(return_value=account)
    monkeypatch.setattr(usage.shutil, "which", lambda name: name)
    monkeypatch.setattr(
        "omnigent.harnesses.codex_native.app_server._configured_app_server_command", lambda: ()
    )
    probe = AsyncMock(return_value=[{"used_percent": 33}])
    monkeypatch.setattr(usage, f"probe_{provider}", probe)
    now = 1.0
    cache = usage.UsageCache(identity, lambda: now)
    first, shared = await asyncio.gather(cache.read(provider), cache.read(provider))
    assert first is shared and first and first.windows == [{"used_percent": 33}]
    assert identity.call_count == 2
    now += 299
    assert await cache.read(provider) is first
    probe.assert_awaited_once()
    now += 1
    probe.side_effect = TimeoutError("private")
    assert await cache.read(provider) is None
    assert await cache.read(provider) is None
    assert probe.await_count == 2
    probe.side_effect = None
    account["email"] = "two@example.test"
    assert await cache.read(provider) is not None
    auth.unlink()
    auth.touch()
    assert await cache.read(provider) is not None
    assert probe.await_count == 4

    async def switch(command: str | tuple[str, ...]):
        account["email"] = "three@example.test"
        return [{"used_percent": 66}]

    now += 300
    probe.side_effect = switch
    assert await cache.read(provider) is None
    probe.side_effect = None
    assert await cache.read(provider) is not None
    if provider == "claude":
        auth.unlink()
        account["local_org_id"] = "first"
        assert await cache.read(provider) is not None
        account["local_org_id"] = "second"
        assert await cache.read(provider) is not None
        assert probe.await_count == 8
    else:
        assert probe.await_count == 6
    account.pop("email")
    assert await cache.read(provider) is None
