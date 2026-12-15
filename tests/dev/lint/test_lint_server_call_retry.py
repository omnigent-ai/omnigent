"""Tests for ``dev/lint/lint_server_call_retry.py``."""

from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path

import pytest
import yaml

import dev.lint.custom_lint as custom_lint
import dev.lint.lint_server_call_retry as lint

_RUNNER = "omnigent/runner/example.py"
_SDK = "sdks/python-client/omnigent_client/_example.py"


def _flagged(source: str, path: str = _RUNNER) -> list[int]:
    return lint.unretried_server_calls(source, path)


_RAW_CALLS = """\
import httpx
import websockets


async def post_event(client, session_id, event):
    return await client.post(f"/v1/sessions/{session_id}/events", json=event)


def import_chat(base_url, payload):
    return httpx.post(f"{base_url}/v1/imports", json=payload)


async def stamp(client, session_id):
    await client.request("PATCH", f"/v1/sessions/{session_id}", json={})


async def open_tunnel(server, runner_id):
    return await websockets.connect(f"{server}/v1/runners/{runner_id}/tunnel")


async def info(client):
    return await client.get(url="/v1/info")
"""


def test_flags_each_kind_of_server_call_sent_once() -> None:
    assert _flagged(_RAW_CALLS) == [6, 10, 14, 18, 22]


def test_ignores_route_definitions_and_other_hosts() -> None:
    source = """\
@app.get("/v1/sessions/{session_id}/resources")
async def resources(session_id): ...


async def other(client):
    await client.get("/internal/v1/turns")
    await client.get("https://api.example.com/repos/v1/x")
    await client.get("/v1beta/models")
    await client.get(path)
"""
    assert _flagged(source) == []


def test_calls_through_the_canonical_modules_pass() -> None:
    source = """\
from omnigent.util.http_retry import retry_wait_seconds, wait_out_rate_limits
from omnigent.util import http_retry
from omnigent.server_rejection import send_waiting_out_rate_limits
import omnigent.sdk_rate_limit as sdk_limits


async def wrapped(client):
    return await wait_out_rate_limits(lambda: client.get("/v1/info"))


async def send(client):
    return await client.post("/v1/sessions", json={})


async def caller(client):
    return await wait_out_rate_limits(lambda: send(client))


async def by_name(client):
    async def once():
        return await client.get("/v1/hosts")

    return await wait_out_rate_limits(once)


async def paced_loop(client, backoff):
    while True:
        resp = await client.post("/v1/sessions/x/events")
        if resp.status_code != 429:
            return resp
        await asyncio.sleep(retry_wait_seconds(resp, backoff=backoff))


async def module_alias(client):
    return await http_retry.wait_out_rate_limits(lambda: client.get("/v1/usage"))


def sync_cli(base_url):
    return send_waiting_out_rate_limits(lambda: httpx.post(f"{base_url}/v1/imports"))


def transport(base_url):
    client = httpx.AsyncClient(transport=sdk_limits.RateLimitRetryTransport(inner))
    return client.get(f"{base_url}/v1/me")


module_level = wait_out_rate_limits(lambda: client.get("/v1/agents"))
"""
    assert _flagged(source) == []


def test_relative_imports_of_the_canonical_module_count() -> None:
    source = """\
from ..util.http_retry import wait_out_rate_limits


async def fetch(client):
    return await wait_out_rate_limits(lambda: client.get("/v1/info"))
"""
    assert _flagged(source) == []


_FACTORY_MODULE = """\
from contextlib import asynccontextmanager

import httpx

from omnigent.sdk_rate_limit import RateLimitRetryTransport


@asynccontextmanager
async def open_daemon_client(base_url):
    transport = RateLimitRetryTransport(httpx.AsyncHTTPTransport())
    async with httpx.AsyncClient(base_url=base_url, transport=transport) as client:
        yield client
"""


def _flagged_with_factories(source: str) -> list[int]:
    factories = lint.retrying_factories({"omnigent/host/daemon_launch.py": _FACTORY_MODULE})
    return lint.unretried_server_calls(source, _RUNNER, factories)


def test_a_helper_whose_callers_all_pass_a_retrying_factory_client_passes() -> None:
    source = """\
async def post_events(client, session_id):
    return await client.post(f"/v1/sessions/{session_id}/events", json={})


async def send_all(client, session_ids):
    for session_id in session_ids:
        await post_events(client, session_id)


async def run(base_url, session_ids):
    async with open_daemon_client(base_url) as client:
        await send_all(client, session_ids)
"""
    assert _flagged(source) == [2]
    assert _flagged_with_factories(source) == []


def test_calls_to_a_harness_subprocess_or_the_runner_are_not_server_calls() -> None:
    source = """\
async def interrupt(process_manager, conv_id):
    harness_client = await process_manager.get_client(conv_id, "any")
    await harness_client.post(f"/v1/sessions/{conv_id}/events", json={})

    async def finish():
        async with harness_client.stream("POST", f"/v1/sessions/{conv_id}/events") as r:
            return r


async def status(process_manager, session_id):
    client = await _running_harness_client(process_manager, session_id)
    return await client.get(f"/v1/sessions/{session_id}/mcp-status")


async def summarize(runner_client, payload):
    return await runner_client.post("/v1/summarize", json=payload)


async def to_server(server_client, process_manager, conv_id):
    harness_client = await process_manager.get_client(conv_id, "any")
    await server_client.post(f"/v1/sessions/{conv_id}/events", json={})
"""
    assert _flagged(source) == [21]


def test_a_nested_harness_binding_does_not_exempt_the_outer_server_client() -> None:
    source = """\
async def outer(client, process_manager):
    async def local():
        client = await process_manager.get_client("session", "any")
        return await client.get("/v1/info")

    return await client.get("/v1/info")
"""
    assert _flagged(source) == [6]


def test_an_inner_parameter_shadows_an_outer_harness_client() -> None:
    source = """\
async def outer(process_manager, server_client):
    client = await process_manager.get_client("session", "any")

    async def send(client):
        return await client.post("/v1/sessions")

    return await send(server_client)
"""
    assert _flagged(source) == [5]


def test_a_retry_in_a_nested_function_does_not_cover_its_parent() -> None:
    source = """\
from omnigent.util.http_retry import wait_out_rate_limits


async def outer(client):
    async def inner():
        return await wait_out_rate_limits(lambda: client.get("/v1/a"))

    await client.post("/v1/b")
    return await inner()
"""
    assert _flagged(source) == [8]


def test_a_helper_retried_at_one_call_site_stays_flagged_for_its_bare_ones() -> None:
    source = """\
from omnigent.util.http_retry import wait_out_rate_limits


async def send(client):
    return await client.get("/v1/info")


async def safe(client):
    return await wait_out_rate_limits(lambda: send(client))


async def unsafe(client):
    return await send(client)


async def ping(client):
    return await client.get("/v1/me")


async def retried_ping(client):
    return await wait_out_rate_limits(ping)


async def bare_ping(client):
    return await ping(client)


async def only_retried(client):
    return await client.get("/v1/hosts")


async def run(client):
    await wait_out_rate_limits(lambda: only_retried(client))
    await wait_out_rate_limits(partial(only_retried, client))
"""
    # send and ping each have a bare caller; only_retried is retried wherever it's used.
    assert _flagged(source) == [5, 17]


def test_a_helper_also_called_from_a_plain_client_stays_flagged() -> None:
    source = """\
async def post_events(client, session_id):
    return await client.post(f"/v1/sessions/{session_id}/events", json={})


async def retried(base_url, session_id):
    async with open_daemon_client(base_url) as client:
        await post_events(client, session_id)


async def plain(base_url, session_id):
    async with open_server_client(base_url) as client:
        await post_events(client, session_id)
"""
    assert _flagged_with_factories(source) == [2]


def test_a_nested_function_in_a_covered_outer_function_passes() -> None:
    source = """\
from omnigent.server_rejection import RateLimitRetryingClient


def session_import(base_url, body):
    client = RateLimitRetryingClient(base_url=base_url)

    async def _create():
        return await client.post("/v1/sessions", json=body)

    return _create()
"""
    assert _flagged(source) == []


def test_a_helper_called_from_a_function_that_only_names_a_canonical_class_stays_flagged() -> None:
    source = """\
from omnigent.util.http_retry import RateLimitGate


async def post_events(client, session_id):
    return await client.post(f"/v1/sessions/{session_id}/events", json={})


async def run(client, session_id):
    gate = RateLimitGate()
    await post_events(client, session_id)
"""
    assert _flagged(source) == [5]


def test_an_opt_out_needs_a_reason() -> None:
    source = """\
async def probe(client):
    await client.get("/v1/info")  # custom-lint: disable=server-call-retry -- liveness probe
    # custom-lint: disable-next=server-call-retry -- must fail fast
    await client.get("/v1/me")
    await client.get("/v1/hosts")  # custom-lint: disable=server-call-retry
    await client.get("/v1/a")  # custom-lint: disable=server-call-retry,sleep-then-assert -- probe
    await client.get("/v1/b")  # custom-lint: disable=sleep-then-assert, server-call-retry -- probe
    await client.get("/v1/c")  # custom-lint: disable=server-call-retry,sleep-then-assert
"""
    # Every opt-out silences its call; the two without a reason are reported on their own.
    assert _flagged(source) == []
    assert lint.opt_outs_without_reason(source) == [5, 8]


def test_a_reasonless_opt_out_is_reported_even_within_the_baseline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    module = tmp_path / "omnigent" / "runner" / "example.py"
    module.parent.mkdir(parents=True)
    module.write_text(
        "async def two(client):\n"
        '    await client.get("/v1/info")\n'
        '    await client.get("/v1/me")  # custom-lint: disable=server-call-retry\n'
    )
    subprocess.run(["git", "add", "-A"], cwd=tmp_path, check=True)
    baseline = tmp_path / "baseline.json"
    # Two grandfathered calls: silencing one without a reason must not pass.
    baseline.write_text(json.dumps({"omnigent/runner/example.py": 2}))
    monkeypatch.setattr(lint, "BASELINE", baseline)
    monkeypatch.chdir(tmp_path)
    violations = lint.check()
    assert [v.split(": ", 1)[0] for v in violations] == [
        "omnigent/runner/example.py:3",
        "omnigent/runner/example.py",
    ]
    assert "needs a reason" in violations[0]
    assert "lower its count" in violations[1]


def test_coverage_belongs_to_one_definition_not_its_name() -> None:
    source = """\
from omnigent.util.http_retry import wait_out_rate_limits


class Safe:
    async def fetch(self, client):
        return await wait_out_rate_limits(lambda: client.get("/v1/info"))


class Unsafe:
    async def fetch(self, client):
        return await client.get("/v1/info")


async def send(client):
    return await client.get("/v1/me")


class Other:
    async def send(self, client):
        return await client.get("/v1/hosts")


async def run(client):
    await wait_out_rate_limits(lambda: send(client))
"""
    # Unsafe.fetch isn't covered by Safe.fetch; `send` has two definitions, so neither is
    # covered by name.
    assert _flagged(source) == [11, 15, 20]


def test_an_unaliased_canonical_import_covers_only_that_module() -> None:
    source = """\
import omnigent.sdk_rate_limit
import omnigent.util.http_retry


async def unrelated(client):
    omnigent.unrelated()
    return await client.get("/v1/info")


async def retried(client):
    return await omnigent.util.http_retry.wait_out_rate_limits(lambda: client.get("/v1/me"))
"""
    assert _flagged(source) == [7]


def test_the_sdk_flags_only_calls_that_bypass_its_client() -> None:
    source = """\
import httpx


class Client:
    async def info(self):
        return await self._http.get(f"{self._base_url}/v1/info")

    def probe(self):
        return httpx.get(f"{self._base_url}/v1/info")
"""
    assert _flagged(source, _SDK) == [9]


@pytest.mark.parametrize(
    ("path", "scanned"),
    [
        ("omnigent/runner/app.py", True),
        ("omnigent/cli.py", True),
        ("omnigent/harnesses/claude_native/forwarder.py", True),
        ("sdks/python-client/omnigent_client/_client.py", True),
        ("omnigent/server/routes/sessions.py", False),
        ("omnigent/util/http_retry.py", False),
        ("omnigent/runner/tests/test_app.py", False),
        ("omnigent/runner/README.md", False),
    ],
)
def test_scope(path: str, scanned: bool) -> None:
    assert lint._scanned(path) is scanned


def test_baseline_rejects_new_calls_and_asks_to_lower_fixed_ones() -> None:
    found = {"omnigent/new.py": [3], "omnigent/kept.py": [5, 9], "omnigent/fixed.py": [2]}
    baseline = {"omnigent/kept.py": 2, "omnigent/fixed.py": 3}
    violations = lint.compare_with_baseline(found, baseline)
    assert [message.split(":", 1)[0] for message in violations] == [
        "omnigent/new.py",
        "omnigent/fixed.py",
    ]
    assert "0 grandfathered" in violations[0]
    assert "lower its count" in violations[1]


def test_the_rule_is_registered() -> None:
    assert any(rule.name == lint.RULE_NAME for rule in custom_lint.RULES)


def test_precommit_hook_runs_when_only_the_baseline_changes() -> None:
    config = yaml.safe_load(Path(".pre-commit-config.yaml").read_text())
    hook = next(
        hook for repo in config["repos"] for hook in repo["hooks"] if hook["id"] == "custom-lint"
    )
    assert re.search(hook["files"], lint.BASELINE.relative_to(Path.cwd()).as_posix())
