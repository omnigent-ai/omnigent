"""E2E: per-request server-config reads with a slow config parse don't freeze the server.

Copying files into a sub-agent reads two limits from the server's config file,
``copy_max_files`` and ``copy_max_total_bytes``, on the event loop. If every read
re-opens and re-parses the file, a slow parse (a large config, a slow or network
filesystem, a loaded host) stalls every other request and socket message the
server handles, once per limit, on every copy.

The server is real, runs on SQLite, and reads its config file through
``OMNIGENT_CONFIG``. A bootstrap fault makes parsing that file slow once the
test writes the delay file: every ``yaml.safe_load`` of the config file waits
that long, in whichever thread runs it, and records whether that thread was the
server's event loop. Nothing else is slowed. While a probe GETs ``/health`` back
to back, the test copies files into a sub-agent. No slowed parse may run on the
loop, and every probe call that overlaps a copy must answer within the limit.
Then it edits ``copy_max_files`` in the file, and the next copy must honor the
new limit.

Run:
    uv run --no-sync pytest \\
        tests/e2e/test_server_config_reads_keep_server_responsive_e2e.py -v -s
"""

from __future__ import annotations

import json
import os
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import httpx
import yaml

from omnigent.runner.identity import OMNIGENT_INTERNAL_WS_ORIGIN
from tests._helpers.live_server import isolated_local_server
from tests._helpers.loop_responsiveness import (
    ProbeWindow,
    ResponsivenessProbe,
    assert_responsive,
    rest_probe,
)
from tests._helpers.session import bundle_files, create_sub_agent_sessions, post_session_bundle

_REPO = Path(__file__).resolve().parents[2]
# Installed before the CLI starts. Reading the delay file per parse keeps startup
# fast: the delay applies only while the test has written the file.
_SLOW_CONFIG_PARSE_BOOTSTRAP = """
import os
import threading
import time

import uvicorn.server
import yaml

_CONFIG = os.path.realpath(os.environ["OMNIGENT_CONFIG"])
_DELAY_FILE = os.environ["E2E_CONFIG_PARSE_DELAY_FILE"]
_HITS_FILE = os.environ["E2E_CONFIG_PARSE_HITS_FILE"]
_loop_threads = set()
_safe_load = yaml.safe_load


def _slow_config_parse(stream):
    name = getattr(stream, "name", None)
    if isinstance(name, str) and os.path.realpath(name) == _CONFIG:
        try:
            with open(_DELAY_FILE) as delay:
                seconds = float(delay.read())
        except FileNotFoundError:
            seconds = 0.0
        where = "loop" if threading.get_ident() in _loop_threads else "worker"
        with open(_HITS_FILE, "a") as hits:
            hits.write(f"{time.time()} {where} {seconds}\\n")
        time.sleep(seconds)
    return _safe_load(stream)


yaml.safe_load = _slow_config_parse

_serve = uvicorn.server.Server.serve


async def _serve_noting_loop_thread(self, *args, **kwargs):
    _loop_threads.add(threading.get_ident())
    return await _serve(self, *args, **kwargs)


uvicorn.server.Server.serve = _serve_noting_loop_thread

from omnigent.cli import main

main()
"""
_PARSE_DELAY_S = 1.5
# A healthy call answers in milliseconds during a copy; a slowed parse on the loop
# holds every call for the whole delay, twice per copy.
_MAX_PROBE_LATENCY_S = 0.5
_MIN_PROBE_CALLS = 5
# A fast copy finishes between two probe calls, so copies repeat for this long.
_BURST_S = 2.0
# Only bounds the burst; the time above ends it.
_MAX_ROUNDS = 1_000
_FILES = 4


def _server_config(copy_max_files: int) -> str:
    """An operator's config file: a few settings plus the copy limits."""
    return yaml.safe_dump(
        {
            "allowed_domains": ["example.com"],
            "automation_trigger_poll_minutes": 10,
            "image_compression_concurrency": 4,
            "session_title_instructions": "Name the session after the task, in a few words.",
            "copy_max_files": copy_max_files,
            "copy_max_total_bytes": 104_857_600,
        },
        sort_keys=False,
    )


@dataclass(frozen=True)
class _TimedCopies:
    """Copy requests made while the parse delay was on, with what overlapped them."""

    label: str
    responses: list[list[httpx.Response]]
    parses: list[tuple[str, float]]
    window: ProbeWindow | None


class _SlowConfig:
    """The test's handles on the config file and the bootstrap fault."""

    def __init__(self, root: Path) -> None:
        root.mkdir(parents=True, exist_ok=True)
        self.config = root / "server-config.yaml"
        self.delay = root / "config-parse-delay-seconds"
        self.hits = root / "config-parse-hits"

    @property
    def env(self) -> dict[str, str]:
        return {
            "OMNIGENT_CONFIG": str(self.config),
            "E2E_CONFIG_PARSE_DELAY_FILE": str(self.delay),
            "E2E_CONFIG_PARSE_HITS_FILE": str(self.hits),
        }

    def slow(self) -> None:
        # Atomic switch-on: a parse reading the file never sees it half-written.
        staged = self.delay.with_name(self.delay.name + ".tmp")
        staged.write_text(str(_PARSE_DELAY_S))
        os.replace(staged, self.delay)

    def parses_between(self, start: float, end: float) -> list[tuple[str, float]]:
        """Config parses that started in ``[start, end]``: ``(loop|worker, delay)``."""
        if not self.hits.exists():
            return []
        rows = (line.split() for line in self.hits.read_text().splitlines() if line.strip())
        return [(where, float(delay)) for at, where, delay in rows if start <= float(at) <= end]


def _create_session(client: httpx.Client) -> tuple[str, str]:
    """Create a session from an uploaded openai-agents bundle; return ``(session, agent)``."""
    name = f"config-loop-{uuid.uuid4().hex[:6]}"
    config = {
        "spec_version": 1,
        "name": name,
        "prompt": "Answer the user.",
        "executor": {
            "type": "omnigent",
            "model": name,
            "config": {"harness": "openai-agents"},
            "auth": {"type": "api_key", "api_key": "unused", "base_url": "http://127.0.0.1:9/v1"},
        },
    }
    created = post_session_bundle(
        client.post,
        "/v1/sessions",
        bundle_files({"config.yaml": yaml.safe_dump(config).encode()}),
        headers={"Origin": OMNIGENT_INTERNAL_WS_ORIGIN},
    )
    created.raise_for_status()
    session_id = str(created.json()["session_id"])
    snapshot = client.get(f"/v1/sessions/{session_id}")
    snapshot.raise_for_status()
    return session_id, str(snapshot.json()["agent_id"])


def _copy(client: httpx.Client, parent: str, child: str, file_ids: list[str]) -> httpx.Response:
    return client.post(
        f"/v1/sessions/{child}/resources/files:copy",
        json={"source_session_id": parent, "file_ids": file_ids},
    )


def _timed(
    label: str,
    slow: _SlowConfig,
    health: ResponsivenessProbe | None,
    requests: list[Callable[[], httpx.Response]],
    *,
    min_s: float = 0.0,
) -> _TimedCopies:
    """Make each of *requests* in turn, in rounds, until *min_s* has passed (one round minimum).

    ``responses[i]`` holds every response to ``requests[i]``.
    """
    responses: list[list[httpx.Response]] = [[] for _ in requests]
    started, started_wall = ResponsivenessProbe.mark(), time.time()
    for _ in range(_MAX_ROUNDS):
        for sent, request in zip(responses, requests, strict=True):
            sent.append(request())
        if ResponsivenessProbe.mark() - started >= min_s:
            break
    ended, ended_wall = ResponsivenessProbe.mark(), time.time()
    window = (
        health.window(started, ended, label=f"GET /health while {label}")
        if health is not None
        else None
    )
    return _TimedCopies(label, responses, slow.parses_between(started_wall, ended_wall), window)


def _loop_problem(call: _TimedCopies) -> str | None:
    """Why *call* fails, or ``None``: no slowed parse on the loop, every probe call fast."""
    assert call.window is not None
    rounds = len(call.responses[0])
    print(
        json.dumps(
            {"request": call.label, "rounds": rounds, "parses": call.parses}
            | call.window.as_dict()
        )
    )
    on_loop = [parse for parse in call.parses if parse[0] == "loop"]
    if on_loop:
        return (
            f"slowed config parses ran on the event loop while {call.label}: {on_loop} "
            f"(expected none); all: {call.parses}\n{call.window.describe()}"
        )
    try:
        assert_responsive(
            call.window, max_latency_s=_MAX_PROBE_LATENCY_S, min_samples=_MIN_PROBE_CALLS
        )
    except AssertionError as stalled:
        return str(stalled)
    return None


def _wait_until_settled(path: Path, settle_s: float = 1.5) -> None:
    """Sleep until *path* was last written or changed more than *settle_s* ago."""
    stat = path.stat()
    changed_at = max(stat.st_mtime_ns, stat.st_ctime_ns) / 1e9
    time.sleep(max(0.0, changed_at + settle_s - time.time()))


def test_copies_with_a_slow_config_parse_keep_other_requests_fast_and_see_edits(
    tmp_path: Path,
) -> None:
    slow = _SlowConfig(tmp_path / "config")
    slow.config.write_text(_server_config(copy_max_files=3))
    with (
        isolated_local_server(
            tmp_path / "server",
            bootstrap=_SLOW_CONFIG_PARSE_BOOTSTRAP,
            env=slow.env,
            cwd=_REPO,
        ) as base_url,
        httpx.Client(base_url=base_url, trust_env=False, timeout=120.0) as client,
    ):
        parent, agent_id = _create_session(client)
        (child,) = create_sub_agent_sessions(client, agent_id=agent_id, parent_id=parent, count=1)
        file_ids = []
        for index in range(_FILES):
            uploaded = client.post(
                f"/v1/sessions/{parent}/resources/files",
                files={"file": (f"notes-{index}.txt", b"shared notes\n" * 64, "text/plain")},
            )
            assert uploaded.status_code == 201, uploaded.text
            file_ids.append(uploaded.json()["id"])
        # The server has read its config; this copy is the request before the slow ones.
        # A file changed in the last second is re-read on every call, so let it settle.
        _wait_until_settled(slow.config)
        warm = _copy(client, parent, child, file_ids[:1])
        assert warm.status_code == 200, warm.text

        with (
            rest_probe(base_url, "/health") as health_call,
            ResponsivenessProbe(health_call, name="health") as health,
        ):
            health.wait_for_samples(5)
            slow.slow()
            try:
                copies = _timed(
                    "copying files into a sub-agent, within and past the configured limit",
                    slow,
                    health,
                    [
                        lambda: _copy(client, parent, child, file_ids[:2]),
                        lambda: _copy(client, parent, child, file_ids),
                    ],
                    min_s=_BURST_S,
                )
                # An operator lowers the limit in place: same file, same size.
                slow.config.write_text(_server_config(copy_max_files=1))
                after_edit = _timed(
                    "copying two files after the limit was lowered to one",
                    slow,
                    None,
                    [lambda: _copy(client, parent, child, file_ids[:2])],
                )
            finally:
                slow.delay.unlink(missing_ok=True)
        one_file = _copy(client, parent, child, file_ids[3:])

    # Positive evidence: every copy did its work, and every four-file copy was refused by
    # the file's limit (the built-in default is higher), so the config was in effect.
    within, past_limit = copies.responses
    for response in within:
        assert response.status_code == 200, response.text
        assert set(response.json()["mapping"]) == set(file_ids[:2])
    for response in past_limit:
        assert response.status_code == 400, response.text
        assert f"Cannot copy {_FILES} files: limit is 3" in response.text

    # The edit applied on the next copy, and that copy re-read the file through the
    # same slow parse, so the fault was live in this run.
    (edited,) = after_edit.responses[0]
    assert edited.status_code == 400, edited.text
    assert "Cannot copy 2 files: limit is 1" in edited.text
    assert one_file.status_code == 200, one_file.text
    assert after_edit.parses, "the edited config file wasn't re-read by the next copy"
    assert all(delay == _PARSE_DELAY_S for _, delay in after_edit.parses), after_edit.parses

    problem = _loop_problem(copies)
    assert problem is None, problem
