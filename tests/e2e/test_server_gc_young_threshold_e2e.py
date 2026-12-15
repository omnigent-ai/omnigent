"""E2E: a raised young-generation GC threshold stops the server promoting request state.

CPython 3.12 runs a full (generation-2) collection, which pauses the whole server for as
long as it takes to walk the long-lived heap, once the objects *promoted* into generation
2 since the last one exceed a quarter of that heap. A generation-1 collection promotes
every young object still alive when it runs. At the interpreter's default threshold
(700), a server answering concurrent requests collects while their frames, rows and
coroutines are still alive, so that short-lived state keeps being promoted and keeps
bringing the next full collection closer.

This boots two real ``omnigent server`` processes on SQLite, one with
``OMNIGENT_SERVER_GC_YOUNG_THRESHOLD`` unset (the default) and one with it set to
``20000``, seeds each with the same sessions through the API (each gets the same
appended items), and sends each the same fixed mix of reads (session list, session
reads, item pages, host list) at the same concurrency. A test-owned ``gc.callbacks``
probe, installed by the bootstrap before the CLI runs and identical on every branch,
counts in the server: collections per generation, and for each generation-1 collection
the survivors it moves into generation 2 (young objects at its start minus the objects
it collected), which is what counts toward the next full collection. The window is
bracketed by ``gc.collect(1)``, so objects still alive at its end are counted too.

Promotions are a count of objects, not a time, so the comparison holds on a loaded
machine. With the threshold raised, the server must promote less than a tenth as many
objects per request as the default server and run no full collection in the window,
report the applied thresholds, and log them once at startup. Every request must succeed
on both servers, and each seeded session must read back exactly what was appended.

    .venv/bin/python -m pytest tests/e2e/test_server_gc_young_threshold_e2e.py -q -s -p no:randomly
"""

from __future__ import annotations

import asyncio
import io
import json
import os
import subprocess
import sys
import tarfile
import time
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml

from tests._helpers.live_server import isolated_local_server

pytestmark = pytest.mark.skipif(
    sys.platform == "win32", reason="the probe answers through files in a POSIX temp dir"
)

THRESHOLD_ENV = "OMNIGENT_SERVER_GC_YOUNG_THRESHOLD"
RAISED_THRESHOLD = 20_000
SESSIONS = 12
ITEMS_PER_SESSION = 30
ROUNDS = 120  # Each round sends every request in the mix once.
CONCURRENCY = 8
# With the threshold raised, promotions per request must be under this share of the default.
MAX_PROMOTION_RATIO = 0.1
# The default server must promote at least this many objects, so the ratio is never judged
# on a window that promoted nothing (the fixed mix promotes ~100x this at the default).
MIN_DEFAULT_PROMOTIONS = 20_000

_PROBE_ENV = "SERVER_GC_PROMOTION_PROBE_DIR"
_ITEM_TEXT = (
    "The handler reads the config once at startup; the cache is keyed by session id, "
    "so entries never expire, and every request walks the whole list. "
) * 4

# Test-owned gc.callbacks counter, run in the server before the CLI; identical on every branch.
_PROMOTION_PROBE_BOOTSTRAP = r"""
import gc as _gc
import json as _json
import os as _os
import threading as _threading
import time as _time

_probe_dir = _os.environ["SERVER_GC_PROMOTION_PROBE_DIR"]
_stats = {"collections": [0, 0, 0], "collected": [0, 0, 0], "promoted": 0}
_young_at_start = {}


def _on_gc(phase, info):
    generation = info["generation"]
    ident = _threading.get_ident()
    if phase == "start":
        if generation == 1:
            _young_at_start[ident] = len(_gc.get_objects(0)) + len(_gc.get_objects(1))
        return
    _stats["collections"][generation] += 1
    _stats["collected"][generation] += info["collected"]
    if generation == 1:
        young = _young_at_start.pop(ident, None)
        if young is not None:
            _stats["promoted"] += max(
                0, young - info["collected"] - info.get("uncollectable", 0)
            )


def _answer(label, request):
    if request.get("collect_young"):
        _gc.collect(1)
    snapshot = {key: (list(v) if isinstance(v, list) else v) for key, v in _stats.items()}
    snapshot["threshold"] = list(_gc.get_threshold())
    path = _os.path.join(_probe_dir, "snap-" + label + ".json")
    with open(path + ".tmp", "w") as out:
        _json.dump(snapshot, out)
    _os.replace(path + ".tmp", path)


def _serve():
    while True:
        _time.sleep(0.02)
        for name in sorted(_os.listdir(_probe_dir)):
            if name.startswith("req-") and name.endswith(".json"):
                path = _os.path.join(_probe_dir, name)
                with open(path) as request:
                    body = _json.load(request)
                _os.unlink(path)
                _answer(name[4:-5], body)


_gc.callbacks.append(_on_gc)
_threading.Thread(target=_serve, name="test-gc-promotion-probe", daemon=True).start()

from omnigent.cli import main

main()
"""


class PromotionProbe:
    """Reads the server's GC counters through the bootstrap's request files."""

    def __init__(self, directory: Path) -> None:
        self.directory = directory
        self._seq = 0

    def snapshot(self, *, collect_young: bool = False) -> dict[str, Any]:
        self._seq += 1
        label = f"{self._seq:03d}"
        request = self.directory / f"req-{label}.json"
        request.with_suffix(".tmp").write_text(json.dumps({"collect_young": collect_young}))
        os.replace(request.with_suffix(".tmp"), request)
        answer = self.directory / f"snap-{label}.json"
        deadline = time.monotonic() + 30
        while not answer.exists():
            assert time.monotonic() < deadline, "server GC probe did not answer"
            time.sleep(0.02)
        return json.loads(answer.read_text())


def _interpreter_thresholds() -> list[int]:
    """This interpreter's default GC thresholds, read in a fresh process."""
    out = subprocess.run(
        [sys.executable, "-c", "import gc; print(list(gc.get_threshold()))"],
        capture_output=True,
        check=True,
        text=True,
    ).stdout
    return json.loads(out)


def _agent_bundle(name: str) -> bytes:
    config = {
        "name": name,
        "prompt": "You are a terse test assistant.",
        "executor": {"harness": "openai-agents", "model": "mock-model", "profile": ""},
    }
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as tar:
        data = yaml.safe_dump(config).encode()
        info = tarfile.TarInfo(f"{name}.yaml")
        info.size = len(data)
        tar.addfile(info, io.BytesIO(data))
    return buffer.getvalue()


def _external_item(session_index: int, index: int) -> dict[str, Any]:
    return {
        "type": "external_conversation_item",
        "data": {
            "item_type": "message",
            "response_id": f"gc-threshold-{session_index}-{index}",
            "item_data": {
                "role": "assistant",
                "agent": "gc-threshold-e2e",
                "content": [{"type": "output_text", "text": f"[{index}] {_ITEM_TEXT}"}],
            },
        },
    }


def _item_text(item: dict[str, Any]) -> str:
    return "".join(part.get("text", "") for part in item.get("content") or [])


@dataclass
class ServerRun:
    """One server's counters over the fixed mix."""

    label: str
    requests: int
    failures: list[str]
    promoted: int
    collections: list[int]
    threshold: list[int]
    stored: dict[int, list[str]]
    log_text: str

    @property
    def promoted_per_request(self) -> float:
        return self.promoted / max(self.requests, 1)

    def report(self) -> dict[str, Any]:
        return {
            "label": self.label,
            "threshold": self.threshold,
            "requests": self.requests,
            "failures": len(self.failures),
            "promoted": self.promoted,
            "promoted_per_request": round(self.promoted_per_request, 1),
            "collections_by_generation": self.collections,
        }


async def _seed(client: httpx.AsyncClient, bundle: bytes) -> list[str]:
    session_ids = []
    for _ in range(SESSIONS):
        created = await client.post(
            "/v1/sessions",
            data={"metadata": json.dumps({})},
            files={"bundle": ("agent.tar.gz", bundle, "application/gzip")},
        )
        assert created.status_code in (200, 201), created.text
        session_ids.append(created.json()["session_id"])
    for session_index, session_id in enumerate(session_ids):
        for index in range(ITEMS_PER_SESSION):
            appended = await client.post(
                f"/v1/sessions/{session_id}/events", json=_external_item(session_index, index)
            )
            assert appended.status_code < 300, appended.text
    return session_ids


async def _mix(client: httpx.AsyncClient, session_ids: list[str]) -> tuple[int, list[str]]:
    """Send ROUNDS rounds of the fixed mix, CONCURRENCY requests in flight at a time."""
    calls = []
    for round_index in range(ROUNDS):
        session_id = session_ids[round_index % len(session_ids)]
        other = session_ids[(round_index * 5 + 3) % len(session_ids)]
        calls += [
            ("GET", "/v1/sessions", {"params": {"limit": 50}}),
            ("GET", f"/v1/sessions/{session_id}", {}),
            ("GET", f"/v1/sessions/{other}", {}),
            ("GET", f"/v1/sessions/{session_id}/items", {"params": {"limit": 50}}),
            ("GET", "/v1/hosts", {}),
        ]
    gate = asyncio.Semaphore(CONCURRENCY)
    failures: list[str] = []

    async def one(method: str, path: str, kwargs: dict[str, Any]) -> None:
        async with gate:
            response = await client.request(method, path, **kwargs)
        if response.status_code >= 400:
            failures.append(f"{method} {path}: {response.status_code} {response.text[:200]}")

    await asyncio.gather(*(one(*call) for call in calls))
    return len(calls), failures


def _server_log_text(server_dir: Path) -> str:
    """The server's own log files (``omni server`` writes them under its HOME)."""
    logs = sorted((server_dir / "server-home" / ".omnigent" / "logs" / "server").glob("*.log"))
    assert logs, f"no server log under {server_dir}"
    return "\n".join(path.read_text(errors="replace") for path in logs)


def _run_server(tmp_path: Path, label: str, threshold: str | None) -> ServerRun:
    probe_dir = tmp_path / f"{label}-probe"
    probe_dir.mkdir()
    server_dir = tmp_path / label
    env: dict[str, str | None] = {_PROBE_ENV: str(probe_dir), THRESHOLD_ENV: threshold}
    with isolated_local_server(
        server_dir, bootstrap=_PROMOTION_PROBE_BOOTSTRAP, env=env
    ) as base_url:
        probe = PromotionProbe(probe_dir)

        async def drive() -> tuple[int, list[str], dict[str, Any], dict[str, Any], dict]:
            limits = httpx.Limits(max_connections=CONCURRENCY * 2)
            async with httpx.AsyncClient(
                base_url=base_url, timeout=60, trust_env=False, limits=limits
            ) as client:
                session_ids = await _seed(client, _agent_bundle(f"gc-threshold-{label}"))
                # One unmeasured pass warms every route's lazy state.
                await _mix(client, session_ids[:2])
                start = probe.snapshot(collect_young=True)
                requests, failures = await _mix(client, session_ids)
                end = probe.snapshot(collect_young=True)
                stored = {}
                for index, session_id in enumerate(session_ids):
                    page = await client.get(
                        f"/v1/sessions/{session_id}/items",
                        params={"limit": 1000, "order": "asc"},
                    )
                    page.raise_for_status()
                    stored[index] = [
                        _item_text(item)
                        for item in page.json()["data"]
                        if item.get("type") == "message"
                    ]
                return requests, failures, start, end, stored

        requests, failures, start, end, stored = asyncio.run(drive())
    run = ServerRun(
        label=label,
        requests=requests,
        failures=failures,
        promoted=end["promoted"] - start["promoted"],
        collections=[end["collections"][g] - start["collections"][g] for g in range(3)],
        threshold=end["threshold"],
        stored=stored,
        log_text=_server_log_text(server_dir),
    )
    print(f"[server-gc-young-threshold] {json.dumps(run.report())}")
    return run


@pytest.fixture(scope="module")
def runs(tmp_path_factory: pytest.TempPathFactory) -> Iterator[dict[str, ServerRun]]:
    tmp_path = tmp_path_factory.mktemp("gc-young-threshold")
    yield {
        "default": _run_server(tmp_path, "default", None),
        "raised": _run_server(tmp_path, "raised", str(RAISED_THRESHOLD)),
    }


@pytest.mark.parametrize("label", ["default", "raised"])
def test_every_request_succeeds_and_items_read_back(
    runs: dict[str, ServerRun], label: str
) -> None:
    """Both servers answer the whole mix, and every seeded session holds what was appended."""
    run = runs[label]
    assert not run.failures, run.failures[:5]
    assert run.requests == ROUNDS * 5
    for session_index, texts in run.stored.items():
        expected = [f"[{index}] {_ITEM_TEXT}" for index in range(ITEMS_PER_SESSION)]
        assert texts == expected, f"session {session_index} read back other items"


def test_default_server_keeps_interpreter_thresholds(runs: dict[str, ServerRun]) -> None:
    """Unset, the server keeps the interpreter's GC thresholds and logs nothing about them."""
    run = runs["default"]
    assert run.threshold == _interpreter_thresholds(), (
        f"unset, the server changed its GC thresholds; {run.report()}"
    )
    assert "Server GC thresholds set to" not in run.log_text


def test_raised_threshold_is_applied_and_logged_once(runs: dict[str, ServerRun]) -> None:
    """The setting replaces the young threshold, keeps the others, and logs it at startup."""
    run, default = runs["raised"], runs["default"]
    expected = [RAISED_THRESHOLD, *default.threshold[1:]]
    assert run.threshold == expected, (
        f"young GC threshold not applied: serving with {run.threshold}, expected {expected}"
    )
    logged = run.log_text.count("Server GC thresholds set to")
    assert logged == 1, f"applied thresholds logged {logged} times, expected once"


def test_raised_threshold_cuts_promotions_and_full_collections(
    runs: dict[str, ServerRun],
) -> None:
    """The same mix promotes under a tenth as many objects and runs no full collection."""
    default, raised = runs["default"], runs["raised"]
    summary = json.dumps([default.report(), raised.report()])
    assert default.promoted >= MIN_DEFAULT_PROMOTIONS, f"default promoted too little; {summary}"
    ratio = raised.promoted_per_request / default.promoted_per_request
    assert ratio < MAX_PROMOTION_RATIO, (
        f"raised threshold promoted {ratio:.1%} of the default per request "
        f"(limit {MAX_PROMOTION_RATIO:.0%}); {summary}"
    )
    assert raised.collections[2] == 0, f"full collections ran at the raised threshold; {summary}"
