"""E2E: an agent's create into a full session family is refused before anything is stored.

A session's nested agents share its family, which holds at most
``MAX_SESSION_FAMILY_MEMBERS`` sessions. When an agent calls ``sys_session_create`` on a
full family, its runner's ``POST /v1/sessions/orchestrated`` must fail with the family-full
error. The server must not first insert the new session, try to join it to the family,
and then delete it again: that work makes a refused create cost about as much as a
successful one, and agents that keep retrying pay it on every attempt.

The server, host, runner and ``openai-agents`` harness are real processes; only the model
is scripted. The lead session's family is filled through the public API (imported sessions
nested under it), then the lead's agent alternates two refused creates in one turn:

- the target: a create into the full family;
- the control: the same create with an unsupported ``reasoning_effort``, which the route
  refuses before any family work.

The server times each request itself (the duration its access log records). The budget is
the ratio of the target's median to the control's: host load moves both alike. The refusal
must carry the family-full error, and the family and the session count must not change.
Before that, with one slot left, two concurrent creates must leave the family at its cap.

The check is behind ``sibling_room_precheck``, which follows ``serving_capacity``. The test
turns on ``serving_capacity``, a flag every branch knows, so the same test runs everywhere.
A second lead first times successful creates into a family with room against the same
control; their ratio is reported for comparing branches, not asserted.

The timing assertion runs only in the latency lane (``OMNIGENT_LATENCY_BUDGETS=1``). Set
``OMNIGENT_TEST_DB_URI`` to a MySQL or PostgreSQL server to run on a durable database::

    OMNIGENT_LATENCY_BUDGETS=1 .venv/bin/python -m pytest \\
        tests/e2e/test_orchestrated_create_full_family_e2e.py -q -s
"""

from __future__ import annotations

import json
import os
import re
import statistics
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import httpx
import pytest
import yaml

from dev.repro_env.runtime import write_model_config
from omnigent.stores.conversation_store import MAX_SESSION_FAMILY_MEMBERS
from omnigent.stores.conversation_store.sqlalchemy_store import FAMILY_FULL_MESSAGE
from tests._helpers.mock_llm import captured_tool_result
from tests._helpers.polling import poll_until
from tests._helpers.server_runner import server_runner
from tests._helpers.session import bundle_files, post_session_bundle, send_user_text
from tests.e2e.conftest import configure_mock_llm, get_mock_requests, set_fallback_mock_llm

_REPO = Path(__file__).resolve().parents[2]
_LATENCY_LANE = os.environ.get("OMNIGENT_LATENCY_BUDGETS") == "1"
_SERVER_DB = os.environ.get("OMNIGENT_TEST_DB_URI", "")

# Refused creates per side, after warmup pairs that are not timed.
_WARMUP_PAIRS = 2
_PAIRS = 12
# Successful creates per side, after warmup pairs, on the second lead.
_CREATED_WARMUP_PAIRS = 1
_CREATED_PAIRS = 6
# Maximum median target/control server-time ratio. Set from base and fixed runs of this
# test (the PR that added it records the calibration); identical on every branch.
_FULL_FAMILY_TO_CONTROL_BUDGET = 2.5

_ACCESS_LINE = re.compile(r'"POST /v1/sessions/orchestrated HTTP/1\.1" (\d{3}) [^"]*?([0-9.]+)ms')


@contextmanager
def _scratch_database(base_uri: str) -> Iterator[str | None]:
    """Yield a fresh database on *base_uri*'s server, or ``None`` for the default SQLite."""
    if not base_uri:
        yield None
        return
    import sqlalchemy as sa

    name = f"omnigent_e2e_{uuid.uuid4().hex[:10]}"
    uri = re.sub(r"/[^/?]*(\?.*)?$", lambda match: f"/{name}{match.group(1) or ''}", base_uri)
    quote = "`" if base_uri.startswith("mysql") else '"'
    engine = sa.create_engine(base_uri, isolation_level="AUTOCOMMIT")
    try:
        with engine.connect() as conn:
            conn.execute(sa.text(f"CREATE DATABASE {quote}{name}{quote}"))
        yield uri
    finally:
        with engine.connect() as conn:
            conn.execute(sa.text(f"DROP DATABASE IF EXISTS {quote}{name}{quote}"))
        engine.dispose()


def _transcript(client: httpx.Client, session_id: str) -> str:
    response = client.get(f"/v1/sessions/{session_id}/items", params={"limit": 200})
    response.raise_for_status()
    return json.dumps(response.json()["data"])


def _import_session(client: httpx.Client, label: str) -> str:
    response = client.post(
        "/v1/imports",
        json={
            "source": "claude",
            "external_session_id": f"family-{label}-{uuid.uuid4().hex}",
            "items": [
                {
                    "type": "message",
                    "response_id": "turn-0",
                    "data": {
                        "role": "user",
                        "content": [{"type": "input_text", "text": f"member {label}"}],
                    },
                }
            ],
        },
    )
    response.raise_for_status()
    return str(response.json()["session_id"])


def _nest(client: httpx.Client, session_id: str, source_id: str | None) -> None:
    response = client.patch(f"/v1/sessions/{session_id}", json={"nest_source_id": source_id})
    assert response.status_code == 200, response.text


def _sessions(client: httpx.Client) -> list[dict]:
    rows: list[dict] = []
    after = None
    while True:
        params: dict[str, object] = {"limit": 100, "expand_families": True, "visibility": "all"}
        if after:
            params["after"] = after
        page = client.get("/v1/sessions", params=params)
        page.raise_for_status()
        body = page.json()
        rows.extend(body["data"])
        if not body.get("has_more"):
            return rows
        after = body["data"][-1]["id"]


def _family_members(client: httpx.Client, family_id: str) -> set[str]:
    return {
        row["id"]
        for row in _sessions(client)
        if isinstance(row.get("family"), dict) and row["family"].get("id") == family_id
    }


def _orchestrated_requests(server_home: Path) -> list[tuple[int, float]]:
    """Each ``POST /v1/sessions/orchestrated`` in the server's access log: (status, server ms).

    The duration is the server's own request timer, which its access log appends.
    """
    logs = sorted((server_home / ".omnigent" / "logs" / "server").glob("server-*.log"))
    return [
        (int(match.group(1)), float(match.group(2)))
        for log in logs
        for match in _ACCESS_LINE.finditer(log.read_text(errors="replace"))
    ]


# The family-full refusal exactly as the server sends it; the runner hands the agent its
# first 200 characters.
_FAMILY_FULL_BODY = json.dumps(
    {"error": {"code": "invalid_input", "message": FAMILY_FULL_MESSAGE}},
    ensure_ascii=False,
    separators=(",", ":"),
)[:200]


def _refusal(tool_result: str) -> str:
    """The server's 400 body (as the runner reports it) in a ``sys_session_create`` result."""
    result = json.loads(tool_result)
    assert result.get("error") == "sys_session_create returned 400", tool_result
    return str(result["detail"])


@pytest.mark.timeout(900)
def test_full_family_create_is_refused_before_it_is_stored(
    tmp_path: Path, isolated_mock_llm_server_url: str
) -> None:
    mock = isolated_mock_llm_server_url
    config = tmp_path / "config"
    write_model_config(config, mock, "claude-sonnet-4-20250514", "gpt-4o")
    allowed = {"PATH", "LANG", "TMPDIR", "OMNIGENT_HARNESS_TMP_PARENT"}
    base_env = {k: v for k, v in os.environ.items() if k in allowed}
    env = {
        "OMNIGENT_DISABLE_CATALOG_LOOKUP": "1",
        "OMNIGENT_NO_UPDATE_CHECK": "1",
        "OMNIGENT_AUTH_PROVIDER": "header",
        "OMNIGENT_LOCAL_SINGLE_USER": "1",
    }
    run = uuid.uuid4().hex[:8]
    with (
        _scratch_database(_SERVER_DB) as database_uri,
        server_runner(
            tmp_path / "stack",
            server_cwd=_REPO,
            # Turns on sibling_room_precheck, which follows it.
            server_env={
                **env,
                "OMNIGENT_CONFIG_HOME": str(config),
                "OMNIGENT_FEATURES": "serving_capacity",
            },
            base_env=base_env,
            database_uri=database_uri,
        ) as stack,
    ):
        stack.start_host(env=env, cwd=_REPO)
        with httpx.Client(base_url=stack.base_url, timeout=120, trust_env=False) as client:
            poll_until(
                lambda: [
                    host
                    for host in client.get("/v1/hosts").json().get("hosts", [])
                    if host.get("status") == "online"
                ],
                timeout_s=90,
            )
            host_id = client.get("/v1/hosts").json()["hosts"][0]["host_id"]
            set_fallback_mock_llm(mock, key="_policy_llm_", text='{"action":"allow","reason":""}')
            spec = {
                "name": "lead",
                "prompt": "Coordinate session work.",
                "spawn": True,
                "executor": {
                    "harness": "openai-agents",
                    "model": "gpt-4o",
                    "auth": {"type": "api_key", "api_key": "mock-key", "base_url": f"{mock}/v1"},
                },
                "skills_filter": "none",
            }

            def start_lead(title: str) -> tuple[str, str]:
                workspace = tmp_path / f"{title.lower()}-ws"
                workspace.mkdir()
                created = post_session_bundle(
                    client.post,
                    "/v1/sessions",
                    bundle_files({"agent.yaml": yaml.safe_dump(spec).encode()}),
                    metadata={"title": title, "host_id": host_id, "workspace": str(workspace)},
                )
                created.raise_for_status()
                session_id = created.json()["session_id"]

                def runner_online() -> bool:
                    runner_id = client.get(f"/v1/sessions/{session_id}").json().get("runner_id")
                    if not runner_id:
                        return False
                    status = client.get(f"/v1/runners/{runner_id}/status")
                    return status.status_code == 200 and status.json().get("online") is True

                poll_until(runner_online, timeout_s=120)
                return session_id, client.get(f"/v1/sessions/{session_id}").json()["agent_id"]

            def turn(
                session_id: str, label: str, calls: list[dict], *, concurrent: bool = False
            ) -> list[str]:
                """Run one turn of *session_id* making *calls*; return their tool results in order.

                Sequential calls are one model response each. Concurrent calls share one
                response, and the harness runs them at the same time.
                """
                ask, done = f"ASK_{run}_{label}", f"END_{run}_{label}"
                tool_calls = [
                    {
                        "name": "sys_session_create",
                        "arguments": json.dumps(args),
                        "call_id": f"{run}-{label}-{i}",
                    }
                    for i, args in enumerate(calls)
                ]
                scripted = (
                    [{"tool_calls": tool_calls}]
                    if concurrent
                    else [{"tool_calls": [call]} for call in tool_calls]
                )
                configure_mock_llm(
                    mock,
                    [*scripted, {"text": done}],
                    match=ask,
                    required_tools=["sys_session_create"],
                )
                send_user_text(client, session_id=session_id, text=ask)
                poll_until(lambda: done in _transcript(client, session_id), timeout_s=300)
                requests = get_mock_requests(mock)
                return [
                    captured_tool_result(requests, f"{run}-{label}-{i}") for i in range(len(calls))
                ]

            def interleaved(pairs: int) -> list[str]:
                order: list[str] = []
                for pair in range(pairs):
                    order += ["control", "target"] if pair % 2 == 0 else ["target", "control"]
                return order

            # Successful creates into a family with room, timed against the control.
            happy, happy_agent = start_lead("Happy")
            happy_create = {"agent_id": happy_agent, "placement": "same_host", "title": "w"}
            happy_order = interleaved(_CREATED_WARMUP_PAIRS + _CREATED_PAIRS)
            logged_before = len(_orchestrated_requests(stack.server_home))
            happy_results = turn(
                happy,
                "created",
                [
                    happy_create
                    if kind == "target"
                    else {**happy_create, "reasoning_effort": "ludicrous"}
                    for kind in happy_order
                ],
            )
            happy_logged = _orchestrated_requests(stack.server_home)[logged_before:]
            assert [status for status, _ in happy_logged] == [
                201 if kind == "target" else 400 for kind in happy_order
            ], happy_logged
            happy_sessions = [
                json.loads(result)["conversation_id"]
                for kind, result in zip(happy_order, happy_results, strict=True)
                if kind == "target"
            ]
            for session_id in happy_sessions:
                deleted = client.delete(f"/v1/sessions/{session_id}")
                assert deleted.status_code == 200, deleted.text
            happy_timed = list(zip(happy_order, happy_logged, strict=True))[
                2 * _CREATED_WARMUP_PAIRS :
            ]
            created_ms = [ms for kind, (_, ms) in happy_timed if kind == "target"]
            created_control_ms = [ms for kind, (_, ms) in happy_timed if kind == "control"]

            lead, agent_id = start_lead("Lead")

            # Leave the lead's family one slot short of its cap, through the public API:
            # imported sessions nested under the lead.
            members = [
                _import_session(client, f"{run}-{i}")
                for i in range(MAX_SESSION_FAMILY_MEMBERS - 2)
            ]
            for member in members:
                _nest(client, member, lead)
            family_id = client.get(f"/v1/sessions/{lead}").json()["family"]["id"]
            assert _family_members(client, family_id) == {lead, *members}
            sessions_before = {row["id"] for row in _sessions(client)}

            target = {"agent_id": agent_id, "placement": "same_host", "title": "worker"}
            control = {**target, "reasoning_effort": "ludicrous"}

            # Two concurrent creates for the last slot: one joins, one is refused, and the
            # family ends at its cap.
            raced = turn(
                lead,
                "race",
                [{**target, "title": "racer-a"}, {**target, "title": "racer-b"}],
                concurrent=True,
            )
            winners = [json.loads(result).get("conversation_id") for result in raced]
            joined = [winner for winner in winners if winner]
            assert len(joined) == 1, raced
            assert _refusal(raced[winners.index(None)]) == _FAMILY_FULL_BODY, raced
            full_family = {lead, *members, joined[0]}
            assert len(full_family) == MAX_SESSION_FAMILY_MEMBERS
            assert _family_members(client, family_id) == full_family
            sessions_full = {*sessions_before, joined[0]}
            assert {row["id"] for row in _sessions(client)} == sessions_full

            # The family is full: time refused creates against the control, interleaved.
            order = interleaved(_WARMUP_PAIRS + _PAIRS)
            logged_before = len(_orchestrated_requests(stack.server_home))
            results = turn(
                lead, "timed", [target if kind == "target" else control for kind in order]
            )
            logged = _orchestrated_requests(stack.server_home)[logged_before:]

            # Every refusal is the route's own: the family-full error, or the control's.
            assert len(logged) == len(order), logged
            for kind, result, (status, _) in zip(order, results, logged, strict=True):
                assert status == 400, (kind, result)
                refusal = _refusal(result)
                if kind == "target":
                    assert refusal == _FAMILY_FULL_BODY, refusal
                else:
                    assert '"code":"invalid_input"' in refusal, refusal
                    assert "reasoning_effort" in refusal, refusal
            # A refused create leaves nothing behind.
            assert _family_members(client, family_id) == full_family
            assert {row["id"] for row in _sessions(client)} == sessions_full

            timed = list(zip(order, logged, strict=True))[2 * _WARMUP_PAIRS :]
            target_ms = [ms for kind, (_, ms) in timed if kind == "target"]
            control_ms = [ms for kind, (_, ms) in timed if kind == "control"]
            ratio = statistics.median(target_ms) / statistics.median(control_ms)
            print(
                json.dumps(
                    {
                        "target_ms": target_ms,
                        "control_ms": control_ms,
                        "target_median_ms": statistics.median(target_ms),
                        "control_median_ms": statistics.median(control_ms),
                        "ratio": round(ratio, 3),
                        "budget": _FULL_FAMILY_TO_CONTROL_BUDGET,
                        "created_ms": created_ms,
                        "created_control_ms": created_control_ms,
                        "created_median_ms": statistics.median(created_ms),
                        "created_to_control": round(
                            statistics.median(created_ms) / statistics.median(created_control_ms),
                            3,
                        ),
                        "database": "sqlite"
                        if database_uri is None
                        else database_uri.split(":")[0],
                        "load1": os.getloadavg()[0],
                    }
                )
            )
            deleted = client.delete(f"/v1/sessions/{joined[0]}")
            assert deleted.status_code == 200, deleted.text

    if _LATENCY_LANE:
        assert ratio <= _FULL_FAMILY_TO_CONTROL_BUDGET, (
            f"A refused full-family create took {ratio:.2f}x the control's server time "
            f"(budget {_FULL_FAMILY_TO_CONTROL_BUDGET}x): target {target_ms} ms, "
            f"control {control_ms} ms"
        )
