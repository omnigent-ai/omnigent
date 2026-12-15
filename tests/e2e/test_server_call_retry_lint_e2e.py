"""E2E: the repo's lint flags a new server call sent without the shared retry, as CI would.

A call planted in runner code is checked by every registered custom lint rule, the set
the ``custom-lint`` pre-commit hook in CI runs, over a git tree holding it. It's also
sent to a real server behind an in-test proxy that answers it with 429 twice:

- sent once, it fails on the first 429, and the lint names it;
- wrapped in ``wait_out_rate_limits``, it rides out the limit, and the lint passes it.

Run with::

    .venv/bin/python -m pytest tests/e2e/test_server_call_retry_lint_e2e.py -v
"""

from __future__ import annotations

import asyncio
import importlib.util
import os
import subprocess
from pathlib import Path
from types import ModuleType

import httpx
import pytest

import dev.lint.custom_lint as custom_lint
from tests._helpers.live_server import isolated_local_server
from tests.e2e.test_cli_server_rejection_e2e import _SHORT_HINT_S, _rate_limit, _RejectingProxy

_PLANTED = "omnigent/runner/planted_server_client.py"
_SENT_ONCE = """\
import httpx


async def fetch_info(client: httpx.AsyncClient) -> httpx.Response:
    return await client.get("/v1/info")
"""
_RETRIED = """\
import httpx

from omnigent.util.http_retry import wait_out_rate_limits


async def fetch_info(client: httpx.AsyncClient) -> httpx.Response:
    return await wait_out_rate_limits(lambda: client.get("/v1/info"), budget_s=30)
"""


def _plant(tree: Path, source: str) -> Path:
    """Write *source* at the planted path in the git *tree* and stage it, as a commit would."""
    path = tree / _PLANTED
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(source)
    subprocess.run(["git", "add", _PLANTED], cwd=tree, check=True)
    return path


def _lint_messages_naming(tree: Path, name: str) -> list[str]:
    """Run every registered custom lint rule over *tree*; keep the messages naming *name*.

    The tree holds only the planted file, so rules that compare a whole-repo baseline also
    report its other files as gone; only messages about *name* matter here.
    """
    messages = []
    cwd = os.getcwd()
    os.chdir(tree)
    try:
        for rule in custom_lint.RULES:
            try:
                violations = rule.check()
            except (OSError, subprocess.CalledProcessError, ValueError):
                continue  # A rule whose inputs this small tree lacks.
            messages += [f"[{rule.name}] {message}" for message in violations if name in message]
    finally:
        os.chdir(cwd)
    return messages


def _load(path: Path) -> ModuleType:
    spec = importlib.util.spec_from_file_location(f"planted_{path.stat().st_mtime_ns}", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


async def _send(module: ModuleType, base_url: str) -> httpx.Response:
    async with httpx.AsyncClient(base_url=base_url, timeout=30.0, trust_env=False) as client:
        return await module.fetch_info(client)


@pytest.mark.timeout(240)
def test_a_server_call_sent_once_is_flagged_and_the_retried_one_rides_out_a_limit(
    tmp_path: Path,
) -> None:
    tree = tmp_path / "tree"
    tree.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=tree, check=True)

    sent_once = _plant(tree, _SENT_ONCE)
    flagged_sent_once = _lint_messages_naming(tree, _PLANTED)
    module_sent_once = _load(sent_once)
    retried = _plant(tree, _RETRIED)
    flagged_retried = _lint_messages_naming(tree, _PLANTED)
    module_retried = _load(retried)

    with isolated_local_server(tmp_path / "server") as base_url:
        limit = _rate_limit("GET", r"/v1/info", _SHORT_HINT_S, times=2)
        proxy = _RejectingProxy(base_url, limit)
        try:
            once = asyncio.run(_send(module_sent_once, proxy.url))
        finally:
            proxy.close()
        proxy = _RejectingProxy(base_url, limit)
        try:
            ridden_out = asyncio.run(_send(module_retried, proxy.url))
            sends = (len(proxy.rejected), len(proxy.forwarded))
        finally:
            proxy.close()

    failures = []
    # The rig: the planted call really is fragile, and the helper really fixes it.
    if once.status_code != 429:
        failures.append(f"the call sent once got {once.status_code} under the limit, not 429")
    if ridden_out.status_code != 200 or sends != (2, 1):
        failures.append(
            f"the retried call got {ridden_out.status_code} after {sends[0]} rejected and "
            f"{sends[1]} forwarded send(s); expected 200 after 2 and 1"
        )
    # The lint: CI's rules must name the fragile call and pass the fixed one.
    if not any("server-call-retry" in message for message in flagged_sent_once):
        failures.append(
            f"no lint rule flagged {_PLANTED}, a server call sent once; "
            f"messages naming it: {flagged_sent_once}"
        )
    if flagged_retried:
        failures.append(f"the lint flagged the retried call: {flagged_retried}")
    assert not failures, "\n".join(failures)
