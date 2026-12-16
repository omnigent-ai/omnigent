"""The runner keeps the Claude permission hook's header snapshot on a live bearer."""

from __future__ import annotations

import asyncio
import time
from pathlib import Path

import jwt
import pytest

from omnigent.harnesses.claude_native import bridge
from omnigent.runner import _entry
from omnigent.runner.native import orchestration
from tests._helpers.polling import poll_until_async


async def test_refresh_writes_each_new_runner_bearer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each renewed runner bearer reaches ``permission_hook.json`` once, past a failed mint."""
    monkeypatch.setattr(bridge, "_TRUSTED_PARENT", tmp_path)
    monkeypatch.setattr(bridge, "_BRIDGE_ROOT", tmp_path / "root")
    bridge_dir = bridge.prepare_bridge_dir(
        "conv_refresh", bridge_id="bridge_refresh", workspace=tmp_path
    )
    bridge.build_hook_settings(
        bridge_dir,
        ap_server_url="http://127.0.0.1:8787",
        ap_auth_headers={"Authorization": "Bearer launch"},
    )
    tokens = iter(["renewed", "renewed", RuntimeError("mint failed"), "renewed-again"])
    written: list[str] = []
    update = bridge.update_permission_hook_auth_headers

    def _recording_update(path: Path, headers: dict[str, str]) -> bool:
        written.append(headers["Authorization"])
        return update(path, headers)

    monkeypatch.setattr(bridge, "update_permission_hook_auth_headers", _recording_update)

    def _next_token() -> str:
        token = next(tokens, "renewed-again")
        if isinstance(token, Exception):
            raise token
        return token

    task = asyncio.create_task(
        orchestration._refresh_claude_permission_hook_auth(
            bridge_dir=bridge_dir,
            server_url="http://127.0.0.1:8787",
            auth_token_factory=_next_token,
            refresh_interval_s=0.01,
        )
    )
    try:
        for _ in range(200):
            if len(written) >= 2:
                break
            await asyncio.sleep(0.01)
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    assert written == ["Bearer renewed", "Bearer renewed-again"]
    snapshot = bridge.read_permission_hook_config(bridge_dir)["ap_auth_headers"]
    assert snapshot["Authorization"] == "Bearer renewed-again"


async def test_refresh_replaces_an_expired_host_bootstrap_bearer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A host-launched runner's hook snapshot moves off the host's bearer once it expires."""
    monkeypatch.setattr(bridge, "_TRUSTED_PARENT", tmp_path)
    monkeypatch.setattr(bridge, "_BRIDGE_ROOT", tmp_path / "root")
    bridge_dir = bridge.prepare_bridge_dir(
        "conv_bootstrap", bridge_id="bridge_bootstrap", workspace=tmp_path
    )
    expired = jwt.encode({"sub": "owner", "exp": int(time.time()) - 60}, "k" * 32)
    bridge.build_hook_settings(
        bridge_dir,
        ap_server_url="http://127.0.0.1:8787",
        ap_auth_headers={"Authorization": f"Bearer {expired}"},
    )
    # Credential discovery stands in for the runner's own renewable source.
    monkeypatch.setattr(
        _entry, "_make_auth_token_factory", lambda *args, **kwargs: lambda: "renewed"
    )
    factory = _entry._InitialAuthTokenFactory(expired, "http://127.0.0.1:8787")

    task = asyncio.create_task(
        orchestration._refresh_claude_permission_hook_auth(
            bridge_dir=bridge_dir,
            server_url="http://127.0.0.1:8787",
            auth_token_factory=factory,
            refresh_interval_s=0.01,
        )
    )

    def snapshot() -> str:
        return bridge.read_permission_hook_config(bridge_dir)["ap_auth_headers"]["Authorization"]

    try:
        for _ in range(100):
            if snapshot() == "Bearer renewed":
                break
            await asyncio.sleep(0.01)
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    assert snapshot() == "Bearer renewed"


@pytest.mark.parametrize(
    ("lifetime_s", "renewed"), [(120, True), (3600, False)], ids=["expiring", "long-lived"]
)
async def test_refresh_renews_a_host_bootstrap_bearer_only_near_expiry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, lifetime_s: int, renewed: bool
) -> None:
    """A host bootstrap is replaced while still valid, and only once it nears expiry."""
    monkeypatch.setattr(bridge, "_TRUSTED_PARENT", tmp_path)
    monkeypatch.setattr(bridge, "_BRIDGE_ROOT", tmp_path / "root")
    bridge_dir = bridge.prepare_bridge_dir(
        "conv_lead", bridge_id="bridge_lead", workspace=tmp_path
    )
    bootstrap = jwt.encode({"sub": "owner", "exp": int(time.time()) + lifetime_s}, "k" * 32)
    bridge.build_hook_settings(
        bridge_dir,
        ap_server_url="http://127.0.0.1:8787",
        ap_auth_headers={"Authorization": f"Bearer {bootstrap}"},
    )
    discoveries: list[str] = []

    def _discover(*args: object, **kwargs: object) -> object:
        discoveries.append(str(kwargs.get("_proxy_bearer")))
        return lambda: "renewed"

    monkeypatch.setattr(_entry, "_make_auth_token_factory", _discover)
    ticks = 0
    call = _entry._InitialAuthTokenFactory.__call__

    def _counted_call(self: _entry._InitialAuthTokenFactory) -> str | None:
        nonlocal ticks
        ticks += 1
        return call(self)

    monkeypatch.setattr(_entry._InitialAuthTokenFactory, "__call__", _counted_call)
    factory = _entry._InitialAuthTokenFactory(bootstrap, "http://127.0.0.1:8787")

    task = asyncio.create_task(
        orchestration._refresh_claude_permission_hook_auth(
            bridge_dir=bridge_dir,
            server_url="http://127.0.0.1:8787",
            auth_token_factory=factory,
            refresh_interval_s=0.01,
        )
    )
    try:
        await poll_until_async(lambda: ticks >= 5, timeout_s=5)
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    snapshot = bridge.read_permission_hook_config(bridge_dir)["ap_auth_headers"]
    if renewed:
        # The mint must still authenticate with the bootstrap, so renewal precedes its expiry.
        assert discoveries == [bootstrap]
        assert snapshot["Authorization"] == "Bearer renewed"
        assert factory() == "renewed"
    else:
        assert discoveries == []
        assert snapshot["Authorization"] == f"Bearer {bootstrap}"
