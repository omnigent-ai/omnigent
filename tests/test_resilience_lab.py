"""Readiness, failure evidence, and process freezing for native resilience labs."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
from contextlib import ExitStack, suppress
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import psutil
import pytest
import yaml

from tests._helpers.polling import poll_until
from tests._helpers.server_runner import ServerRunner
from tests._helpers.stdio_jsonrpc import read_json_line
from tests.e2e.resilience import conftest as resilience_fixtures
from tests.e2e.resilience.lab import lab as lab_module
from tests.e2e.resilience.lab import report as report_module
from tests.e2e.resilience.lab.events import EventLog
from tests.e2e.resilience.lab.lab import Lab, LabConfig
from tests.e2e.resilience.lab.observe import Observation, SessionWatcher
from tests.e2e.resilience.lab.processes import frozen
from tests.e2e.resilience.lab.report import ScenarioReport
from tests.e2e.resilience.scenarios import _contract


def test_frozen_skips_unreaped_child_and_resumes_parent() -> None:
    """An exited child must not stall freezing while its stopped parent cannot reap it."""
    program = """
import json
import os

child = os.fork()
if child == 0:
    os.read(0, 1)
    os._exit(0)
print(json.dumps({"child": child}), flush=True)
os.waitpid(child, 0)
print(json.dumps({"reaped": True}), flush=True)
os.read(0, 1)
"""
    parent = subprocess.Popen(
        [sys.executable, "-c", program],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    assert parent.stdin is not None and parent.stdout is not None
    try:
        child = psutil.Process(int(read_json_line(parent.stdout, timeout_s=5)["child"]))
        parent_process = psutil.Process(parent.pid)
        events = EventLog()
        with frozen([parent_process], events):
            parent.stdin.write("x")
            parent.stdin.flush()
            poll_until(
                lambda: child.status() == psutil.STATUS_ZOMBIE,
                timeout_s=2,
                interval_s=0.01,
            )
            started = time.monotonic()
            with frozen([parent_process, child], events):
                assert time.monotonic() - started < 2
                assert parent_process.status() == psutil.STATUS_STOPPED
                assert child.status() == psutil.STATUS_ZOMBIE
        assert read_json_line(parent.stdout, timeout_s=2) == {"reaped": True}
        assert parent_process.status() != psutil.STATUS_STOPPED
    finally:
        with suppress(ProcessLookupError):
            os.killpg(parent.pid, signal.SIGCONT)
        parent.stdin.close()
        try:
            parent.wait(timeout=5)
        except subprocess.TimeoutExpired:
            os.killpg(parent.pid, signal.SIGKILL)
            parent.wait(timeout=5)
        parent.stdout.close()


@pytest.mark.parametrize(
    "helper,scenario",
    [
        pytest.param("lab", "rpc-delay", id="lab"),
        pytest.param("lab", "rpc-timeout", id="lab-rpc-timeout-once"),
        pytest.param("server-runner", "rpc-delay", id="server-runner"),
        pytest.param("server-runner", "rpc-timeout", id="server-runner-rpc-timeout-once"),
        pytest.param("server-runner", "unrelated-host", id="server-runner-unrelated-host"),
        pytest.param("server-runner", "deadline", id="server-runner-deadline"),
        pytest.param("lab", "remaining-budget", id="lab-rpc-remaining-budget"),
        pytest.param("lab", "late-success", id="lab-rpc-late-success"),
        pytest.param("lab", "final-sleep-budget", id="lab-final-sleep-budget"),
        pytest.param("server-runner", "remaining-budget", id="server-runner-rpc-remaining-budget"),
        pytest.param("server-runner", "late-success", id="server-runner-rpc-late-success"),
        pytest.param("lab", "host-exit", id="lab-host-exit"),
        pytest.param("server-runner", "host-exit", id="server-runner-host-exit"),
    ],
)
def test_host_startup_waits_for_rpc_when_online_row_precedes_tunnel(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, helper: str, scenario: str
) -> None:
    host_id = "a" * 32
    rpc_attempted = False
    rpc_ready = False
    clock = SimpleNamespace(now=0.0)
    spawned_env = {}
    request_timeouts = []
    rpc_timeouts = []

    def advance_clock(seconds: float) -> None:
        clock.now += seconds if scenario == "final-sleep-budget" else max(seconds, 0.1)

    sleep = Mock(side_effect=advance_clock)

    def respond(request: httpx.Request) -> httpx.Response:
        nonlocal rpc_attempted, rpc_ready
        assert request.method == "GET"
        request_timeouts.append(request.extensions["timeout"])
        if request.url.path == "/v1/hosts":
            if scenario == "deadline":
                clock.now = 1.0
            # The database commit can be visible before the tunnel is registered.
            rows = [{"host_id": host_id, "status": "online"}]
            if scenario == "unrelated-host":
                rows.insert(0, {"host_id": "unrelated-host", "status": "online"})
            return httpx.Response(200, json={"hosts": rows})
        if request.url.path == "/v1/hosts/unrelated-host/filesystem":
            return httpx.Response(200, json={"data": []})
        assert request.url.path == f"/v1/hosts/{host_id}/filesystem"
        assert request.url.params["limit"] == "1"
        rpc_timeouts.append(request.extensions["timeout"])
        if scenario == "deadline":
            rpc_ready = True
            return httpx.Response(200, json={"data": []})
        if not rpc_attempted:
            rpc_attempted = True
            if scenario == "rpc-timeout":
                raise httpx.ReadTimeout("host tunnel is not ready", request=request)
            if scenario in {"remaining-budget", "late-success"}:
                clock.now = 0.75
            if scenario == "final-sleep-budget":
                clock.now = 0.99
            return httpx.Response(
                409, json={"error": {"code": "conflict", "message": "host is offline"}}
            )
        rpc_ready = True
        if scenario == "late-success":
            clock.now = 1.1
        return httpx.Response(200, json={"object": "list", "data": [], "has_more": False})

    with ExitStack() as resources:
        observer = resources.enter_context(
            httpx.Client(transport=httpx.MockTransport(respond), base_url="http://test")
        )
        if helper == "lab":
            # Readiness needs no constructor sockets, TLS material, or process cleanup.
            lab = Lab.__new__(Lab)
            lab.host_id = host_id
            lab._proxies = Mock(host=Mock(url="http://test"))
            monkeypatch.setattr(lab, "_host_side_env", dict)
            monkeypatch.setattr(
                lab,
                "_spawn",
                lambda *_: Mock(
                    running=scenario != "host-exit", log_tail=lambda: "host-startup-marker"
                ),
            )
            lab.observer = observer
            monkeypatch.setattr(
                "tests.e2e.resilience.lab.lab.time",
                SimpleNamespace(monotonic=lambda: clock.now, sleep=sleep),
            )
            monkeypatch.setattr(
                "tests.e2e.resilience.lab.lab._POLL_S",
                0.25 if scenario == "final-sleep-budget" else 0,
            )
            if scenario in {"remaining-budget", "late-success", "final-sleep-budget"}:
                monkeypatch.setattr("tests.e2e.resilience.lab.lab._STARTUP_TIMEOUT_S", 1.0)
            start_host = lab._start_host
        else:
            stack = ServerRunner(
                tmp_path / "stack",
                resources,
                server_bootstrap=None,
                server_env={},
                base_env={},
                server_cwd=None,
                workspace=None,
                database_uri=None,
                artifact_location=None,
                binding_token="example-token",
                health_timeout=1,
                poll_interval=0,
            )
            stack.host_id = host_id

            def spawn(*args, **kwargs):
                spawned_env.update(args[3])
                return Mock(
                    poll=lambda: 23 if scenario == "host-exit" else None,
                    returncode=23 if scenario == "host-exit" else None,
                )

            monkeypatch.setattr(stack, "_client", observer)
            monkeypatch.setattr(stack, "_spawn", spawn)
            if scenario == "host-exit":
                stack.log_path("host").write_text("host-startup-marker")
            monkeypatch.setattr(
                "tests._helpers.server_runner.time",
                SimpleNamespace(monotonic=lambda: clock.now, sleep=sleep),
            )
            start_host = stack.start_host
        if scenario == "host-exit":
            error = RuntimeError if helper == "lab" else AssertionError
            with pytest.raises(error, match="exited") as raised:
                start_host()
            assert "host-startup-marker" in str(raised.value)
            assert not request_timeouts, "An exited host must fail before any readiness request"
            sleep.assert_not_called()
        elif scenario in {"deadline", "late-success", "final-sleep-budget"}:
            error = TimeoutError if helper == "lab" else AssertionError
            with pytest.raises(error, match=r"host daemon|never became ready"):
                start_host()
            if scenario == "deadline":
                assert not rpc_ready, "No host RPC may start after the readiness deadline"
                assert request_timeouts[0]["read"] <= 1.0
            elif scenario == "final-sleep-budget":
                assert not rpc_ready
                assert len(request_timeouts) == len(rpc_timeouts) == 1
                sleep.assert_called_once_with(pytest.approx(0.01))
                assert clock.now == pytest.approx(1.0)
            else:
                assert rpc_ready, "The deadline must reject the late successful RPC"
        else:
            start_host()
            assert rpc_ready, "Host startup returned before the host could answer an RPC"
        if scenario == "rpc-timeout":
            assert len(rpc_timeouts) == 2
        if scenario in {"remaining-budget", "late-success"}:
            assert len(rpc_timeouts) == 2
            assert 0 < rpc_timeouts[0]["read"] <= 1.0
            assert 0 < rpc_timeouts[1]["read"] <= 0.25
        if helper == "server-runner":
            assert spawned_env["OMNIGENT_HOST_ID"] == host_id
            assert spawned_env["OMNIGENT_HOST_NAME"]


def test_runner_readiness_stops_after_health_exhausts_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = SimpleNamespace(now=0.0)
    requests = []
    sleep = Mock()

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append((request.url.path, request.extensions["timeout"]))
        assert request.url.path == "/health", "Runner status started after the health deadline"
        clock.now = 1.0
        return httpx.Response(200, json={"status": "ok"})

    stack = ServerRunner.__new__(ServerRunner)
    stack.base_url = "http://test"
    stack.runner_id = "example-runner"
    stack.server = stack.runner = stack.host = None
    stack._health_timeout = 1.0
    stack._poll_interval = 0.0
    monkeypatch.setattr(stack, "log_tail", lambda: "runner-readiness-marker")
    monkeypatch.setattr(
        "tests._helpers.server_runner.time",
        SimpleNamespace(monotonic=lambda: clock.now, sleep=sleep),
    )
    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        stack._client = client
        with pytest.raises(AssertionError, match="never became ready") as raised:
            stack._wait_ready(runner=True)

    assert "runner-readiness-marker" in str(raised.value)
    assert [path for path, _ in requests] == ["/health"]
    assert requests[0][1]["read"] == 1.0
    assert clock.now == 1.0
    sleep.assert_not_called()


@pytest.mark.parametrize(
    "outcome,keep",
    [
        ("passed", False),
        ("failed", False),
        ("setup-failed", False),
        ("startup-failed", False),
        ("xfail", False),
        ("passed", True),
    ],
)
def test_lab_fixture_retains_failure_evidence_without_moving_working_root(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, outcome: str, keep: bool
) -> None:
    root = tmp_path / "caller-root"
    root.mkdir()
    (root / "working-file").write_text("retained locally")
    evidence = tmp_path / "pytest-base" / "test-case"
    lab = Lab.__new__(Lab)
    lab._stop_started = False
    lab.root = root
    lab.events = EventLog()
    lab.observer = None
    if outcome == "startup-failed":
        lab._start = Mock(side_effect=RuntimeError("synthetic startup failure"))
        lab._port_reservations = Mock()
        lab._clients = []
        lab.model = None
        lab._processes = []
        lab._kill_stray_host_processes = Mock()
        lab._proxies = None
        lab._loop = Mock()
        lab.start = Mock(wraps=lab.start)
        lab.stop = Mock(wraps=lab.stop)
    else:
        lab.start = Mock(return_value=lab)
        lab.stop = Mock()
    lab.remove = Mock(wraps=lab.remove)
    lab.describe = Mock(return_value="synthetic lab")
    lab.write_diagnostics = Mock(wraps=lab.write_diagnostics)
    order = Mock()
    order.attach_mock(lab.write_diagnostics, "retain")
    order.attach_mock(lab.stop, "stop")
    constructor = Mock(return_value=lab)
    monkeypatch.setattr(resilience_fixtures, "Lab", constructor)
    monkeypatch.setattr(resilience_fixtures, "require_tmux", lambda: None)
    monkeypatch.setenv(resilience_fixtures.KEEP_ENV, "1" if keep else "0")
    report = SimpleNamespace(failed=outcome in {"failed", "setup-failed", "startup-failed"})
    if outcome == "xfail":
        report.wasxfail = "synthetic expected failure"
    request = SimpleNamespace(node=SimpleNamespace(_resilience_call=report))
    if outcome in {"setup-failed", "startup-failed"}:
        request.node = SimpleNamespace(_resilience_setup=report)
    fixture = resilience_fixtures.lab_factory.__wrapped__(request, evidence)
    start = next(fixture)
    if outcome == "startup-failed":
        with pytest.raises(RuntimeError, match="synthetic startup failure"):
            start(root=root)
    else:
        assert start(root=root) is lab
    assert constructor.call_args.args[0].root == root
    with pytest.raises(StopIteration):
        next(fixture)

    failed = outcome != "passed"
    assert lab.root == root
    if outcome == "startup-failed":
        assert lab.stop.call_count == 2
    else:
        lab.stop.assert_called_once_with()
    assert lab.remove.call_count == (0 if failed or keep else 1)
    assert (root / "working-file").exists() == (failed or keep)
    assert root.exists() == (failed or keep)
    assert (evidence / "resilience-diagnostics" / "lab-0.json").exists() == failed
    if failed:
        lab.write_diagnostics.assert_called_once_with(
            evidence / "resilience-diagnostics" / "lab-0.json"
        )
        assert [call[0] for call in order.mock_calls] == (
            ["stop", "retain", "stop"] if outcome == "startup-failed" else ["retain", "stop"]
        )
        payload = json.loads((evidence / "resilience-diagnostics" / "lab-0.json").read_text())
        assert payload["captured_before_stop"] is (outcome != "startup-failed")
    else:
        lab.write_diagnostics.assert_not_called()


@pytest.mark.parametrize("snapshot_budget", [False, True], ids=["export-error", "snapshot-budget"])
def test_lab_diagnostic_failure_still_stops_all_labs(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    snapshot_budget: bool,
) -> None:
    clock = SimpleNamespace(now=0.0)
    monkeypatch.setattr(
        lab_module, "time", SimpleNamespace(time=lambda: 123.0, monotonic=lambda: clock.now)
    )
    timeouts = []
    stop_times = []

    def respond(request: httpx.Request) -> httpx.Response:
        timeouts.append(request.extensions["timeout"]["read"])
        clock.now += 0.75 if len(timeouts) % 2 else 1.25
        if len(timeouts) % 2 == 0:
            raise httpx.ReadTimeout("private-diagnostic-error", request=request)
        return httpx.Response(200, json={"status": "idle"})

    labs = []
    with httpx.Client(
        base_url="http://example.test", transport=httpx.MockTransport(respond)
    ) as observer:
        for index in range(2):
            lab = Lab.__new__(Lab)
            lab._stop_started = False
            lab.root = tmp_path / f"working-{index}"
            lab.events = EventLog()
            lab.observer = observer
            lab.start = Mock(return_value=lab)
            lab.stop = Mock(side_effect=lambda: stop_times.append(clock.now))
            lab.remove = Mock()
            lab.describe = Mock(return_value="synthetic lab")
            for session in range(10):
                lab.events.emit("lab", "session_created", session_id=f"conv_{session:032x}")
            if not snapshot_budget:
                lab.write_diagnostics = Mock(side_effect=OSError("private-diagnostic-error"))
            labs.append(lab)
        monkeypatch.setattr(resilience_fixtures, "Lab", Mock(side_effect=labs))
        monkeypatch.setattr(resilience_fixtures, "require_tmux", lambda: None)
        request = SimpleNamespace(
            node=SimpleNamespace(_resilience_call=SimpleNamespace(failed=True))
        )
        fixture = resilience_fixtures.lab_factory.__wrapped__(request, tmp_path)
        start = next(fixture)
        start()
        start()
        with pytest.raises(StopIteration):
            next(fixture)
    for lab in labs:
        lab.stop.assert_called_once_with()
        lab.remove.assert_not_called()
    assert "private-diagnostic-error" not in capsys.readouterr().out
    if snapshot_budget:
        assert timeouts == [2.0, 1.25, 2.0, 1.25]
        assert stop_times == [2.0, 4.0]
        for index in range(2):
            raw = (tmp_path / "resilience-diagnostics" / f"lab-{index}.json").read_text()
            payload = json.loads(raw)
            assert [snapshot["read_status"] for snapshot in payload["sessions"]] == [
                "ok",
                "unavailable",
            ]
            assert payload["sessions_omitted"] == 8
            assert payload["snapshot_budget_exhausted"] is True
            assert "private-diagnostic-error" not in raw


@pytest.mark.parametrize(
    "invalid_tail,churn,events_omitted",
    [
        (False, "none", 0),
        (True, "none", 0),
        (False, "proxy", 14),
        (False, "discovery", 14),
        (False, "native", 0),
    ],
    ids=["valid-tail", "invalid-tail", "proxy-churn", "discovery-churn", "native-bounds"],
)
def test_lab_diagnostics_bound_aggregate_history_and_session_snapshots(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    invalid_tail: bool,
    churn: str,
    events_omitted: int,
) -> None:
    monkeypatch.setattr(
        lab_module, "time", SimpleNamespace(time=lambda: 123.0, monotonic=lambda: 0.0)
    )
    lab = Lab.__new__(Lab)
    lab._stop_started = False
    lab.root = tmp_path / "working"
    lab.events = EventLog()
    identities = [f"conv_{index:032x}" for index in range(10)]
    if churn == "discovery":
        for index in range(4097):
            lab.events.emit("lab", "session_created", session_id=f"conv_f{index:031x}")
    for identity in identities:
        lab.events.emit("lab", "session_created", session_id=identity)
    for index in range(3):
        lab.events.emit(
            "observer",
            "timeline",
            session_id=identities[index],
            observations=[
                {
                    "wall": wall,
                    "source": "snapshot",
                    "status": "private-invalid-status"
                    if invalid_tail and wall >= 3404
                    else "running",
                }
                for wall in range(index * 2500, (index + 1) * 2500)
            ],
        )
    if churn == "proxy":
        for index in range(4097):
            lab.events.emit("proxy:host", "connect", conn=index, tag="runner.tunnel")
    if churn == "native":
        bridge = lab.root / "t" / "omnigent-123" / "claude-native" / ("c" * 32)
        bridge.mkdir(parents=True)
        for index in range(130):
            launch_id = f"{index:032x}"
            (bridge / f"lifecycle-{launch_id}.json").write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "terminal_instance_id": "d" * 32,
                        "launch_id": launch_id,
                        "events": [
                            {"event_name": "Stop", "recorded_at": hook} for hook in range(20)
                        ],
                    }
                )
            )
    requests = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request.url.path)
        return httpx.Response(200, json={"status": "idle"})

    destination = tmp_path / "resilience-diagnostics" / "lab-0.json"
    with httpx.Client(
        base_url="http://example.test", transport=httpx.MockTransport(respond)
    ) as observer:
        lab.observer = observer
        lab.write_diagnostics(destination)
    raw = destination.read_text()
    payload = json.loads(raw)
    assert payload["events_omitted"] == events_omitted
    if churn == "proxy":
        assert len(payload["events"]) == 4096
        assert [event["conn"] for event in payload["events"]] == list(range(1, 4097))
    elif churn == "discovery":
        assert len(payload["events"]) == 4093
        assert [event["session_id"] for event in payload["events"][-10:]] == identities
    else:
        assert [event["session_id"] for event in payload["events"]] == identities
    assert [observation["wall"] for observation in payload["observations"]] == (
        [] if invalid_tail else list(range(3404, 7500))
    )
    assert payload["observations_omitted"] == 3404
    assert [snapshot["session_id"] for snapshot in payload["sessions"]] == identities[:8]
    assert requests == [f"/v1/sessions/{identity}" for identity in identities[:8]]
    assert payload["sessions_omitted"] == (4085 if churn == "discovery" else 2)
    assert payload["discovery_events_omitted"] == (14 if churn == "discovery" else 0)
    assert payload["snapshot_budget_exhausted"] is False
    assert "private-invalid-status" not in raw
    if churn == "native":
        native = payload["native_lifecycle"]
        assert native["candidates"] == 130
        assert native["omitted"] == 2
        assert native["rejected"] == 0
        assert len(native["records"]) == 128
        assert [record["launch_id"] for record in native["records"]] == [
            f"{index:032x}" for index in range(128)
        ]
        for record in native["records"]:
            assert record["events"] == [
                {"event_name": "Stop", "recorded_at": hook} for hook in range(4, 20)
            ]


@pytest.mark.parametrize("snapshot_available", [True, False])
def test_lab_diagnostics_project_records_and_upload_only_safe_file(
    tmp_path: Path, snapshot_available: bool
) -> None:
    root = tmp_path / "lab-working-root"
    root.mkdir()
    session_id = "conv_" + "a" * 32
    launch_id = "b" * 32
    private = "private-content-must-stay-local"
    lab = Lab.__new__(Lab)
    lab._stop_started = False
    lab.root = root
    lab.config = LabConfig(root=root)
    lab.events = EventLog()
    lab.events.emit(
        "lab",
        "session_created",
        session_id=session_id,
        harness="claude",
        env=private,
        config=private,
        keys=private,
        credentials=private,
        database=private,
        raw_model_payload=private,
    )
    lab.events.emit("lab", "process_start", process="runner", pid=123, argv=private)
    lab.events.emit("proxy:host", "connect", conn=4, tag="runner.tunnel", request=private)
    lab.events.emit(private, private, headers=private)
    lab.events.emit(
        "observer",
        "timeline",
        session_id=session_id,
        observations=[
            {"wall": 10.0, "source": "stream", "status": "idle", "headers": private},
            {"wall": 11.0, "source": "stream", "status": "running"},
            {"wall": 12.0, "source": "snapshot", "status": "running", "runner_online": True},
            {"wall": 12.5, "source": "stream", "status": "launching"},
            {"wall": 13.0, "source": "stream", "status": private},
            {"wall": float("nan"), "source": private, "status": private},
        ],
    )
    bridge = root / "t" / "omnigent-123" / "claude-native" / ("c" * 32)
    bridge.mkdir(parents=True)
    lifecycle = {
        "schema_version": 1,
        "terminal_instance_id": "d" * 32,
        "launch_id": launch_id,
        "launch_session_id": session_id,
        "events": [
            {
                "event_name": "Stop",
                "recorded_at": 11.5,
                "claude_session_id": "e" * 32,
                "bridge_session_id": session_id,
                "payload": private,
                "source": private,
            }
        ],
        "headers": private,
    }
    (bridge / f"lifecycle-{launch_id}.json").write_text(json.dumps(lifecycle))
    for path in (
        root / "config.yaml",
        root / "chat.db",
        bridge / "bridge.json",
        root / "events.jsonl",
    ):
        path.write_text(private)
    (root / "logs").mkdir()
    (root / "logs" / "runner.log").write_text(private)

    def respond(request: httpx.Request) -> httpx.Response:
        assert request.url.path == f"/v1/sessions/{session_id}"
        assert request.url.params.get("include_items") == "false"
        assert request.extensions["timeout"]["read"] <= 2
        if not snapshot_available:
            raise RuntimeError(private)
        return httpx.Response(
            200,
            json={
                "status": "running",
                "runner_online": True,
                "metadata": private,
                "labels": {"token": private},
            },
        )

    evidence = tmp_path / "pytest-base" / "test-case" / "resilience-diagnostics"
    destination = evidence / "lab-0.json"
    with httpx.Client(
        base_url="http://example.test", transport=httpx.MockTransport(respond)
    ) as observer:
        lab.observer = observer
        lab.write_diagnostics(destination)
    raw = destination.read_text()
    payload = json.loads(raw)
    assert private not in raw
    assert str(root) not in raw
    expected_snapshot = {"session_id": session_id, "read_status": "unavailable"}
    if snapshot_available:
        expected_snapshot.update(read_status="ok", status="running", runner_online=True)
    assert payload["sessions"] == [expected_snapshot]
    assert [item["status"] for item in payload["observations"]] == [
        "idle",
        "running",
        "running",
        "launching",
    ]
    assert [item["wall"] for item in payload["observations"]] == [10.0, 11.0, 12.0, 12.5]
    assert payload["events"][1]["pid"] == 123
    assert payload["events"][2]["conn"] == 4
    assert payload["native_lifecycle"]["candidates"] == 1
    assert payload["native_lifecycle"]["rejected"] == payload["native_lifecycle"]["omitted"] == 0
    assert payload["native_lifecycle"]["records"][0]["terminal_instance_id"] == "d" * 32
    assert payload["native_lifecycle"]["records"][0]["events"] == [
        {
            "event_name": "Stop",
            "recorded_at": 11.5,
            "claude_session_id": "e" * 32,
            "bridge_session_id": session_id,
        }
    ]
    assert (root / "config.yaml").read_text() == private

    for name in ("config.yaml", "private.json", "runner.log", "lab-0.db"):
        (evidence / name).write_text(private)
    action = yaml.safe_load(
        (Path(__file__).resolve().parents[1] / ".github/actions/e2e-run/action.yml").read_text()
    )
    upload = next(
        step
        for step in action["runs"]["steps"]
        if step.get("name") == "Upload server logs on failure"
    )
    selectors = [
        line for line in upload["with"]["path"].splitlines() if "resilience-diagnostics" in line
    ]
    selected = {
        path
        for selector in selectors
        for path in (tmp_path / "pytest-base").glob("**/" + selector.split("/**/", 1)[1])
    }
    assert selected == {destination}


@pytest.mark.parametrize(
    "invalid",
    [
        "file-link",
        "self-loop",
        "directory-link",
        "oversize",
        "malformed",
        "nested",
        "events-object",
        "identity-mismatch",
        "hardlink",
        "nonregular",
        "at-limit",
    ],
)
def test_lab_diagnostics_reject_outside_or_invalid_native_records(
    tmp_path: Path, invalid: str
) -> None:
    lab = Lab.__new__(Lab)
    lab._stop_started = False
    lab.root = tmp_path / "working"
    lab.config = LabConfig(root=lab.root)
    lab.events = EventLog()
    lab.events.emit("lab", "process_start", process="runner", pid=123)
    session_id = "conv_" + "a" * 32
    lab.events.emit(
        "observer",
        "timeline",
        session_id=session_id,
        observations=[{"wall": 1.0, "source": "stream", "status": "running"}],
    )
    lab.observer = None
    bridge = lab.root / "t" / "omnigent-123" / "claude-native" / ("c" * 32)
    bridge.mkdir(parents=True)
    launch_id = "b" * 32
    path = bridge / f"lifecycle-{launch_id}.json"
    value = {
        "schema_version": 1,
        "terminal_instance_id": "d" * 32,
        "launch_id": launch_id,
        "events": [{"event_name": "Stop", "recorded_at": 1.0}],
    }
    outside = tmp_path / "outside"
    outside.mkdir()
    source = outside / path.name
    source.write_text(json.dumps(value))
    if invalid == "file-link":
        path.symlink_to(source)
    elif invalid == "hardlink":
        path.hardlink_to(source)
        assert path.stat().st_nlink == 2
    elif invalid == "nonregular":
        path.mkdir()
    elif invalid == "self-loop":
        path.symlink_to(path.name)
    elif invalid == "directory-link":
        bridge.rmdir()
        bridge.symlink_to(outside, target_is_directory=True)
    elif invalid == "oversize":
        path.write_text(json.dumps({**value, "payload": "x" * 32768}))
    elif invalid == "malformed":
        path.write_text("private-invalid-json")
    elif invalid == "nested":
        path.write_text('{"payload":' + "[" * 16000 + "0" + "]" * 16000 + "}")
    elif invalid == "events-object":
        path.write_text(json.dumps({**value, "events": {}}))
    else:
        path.write_text(json.dumps({**value, "launch_id": "a" * 32}))
    sibling_bridge = bridge.parent / ("e" * 32)
    sibling_bridge.mkdir()
    sibling_id = "f" * 32
    sibling_value = {
        **value,
        "launch_id": sibling_id,
        "events": [{"event_name": "Stop", "recorded_at": 2.0, "payload": "private-invalid-json"}],
    }
    # The byte-limit case pads the healthy sibling beside the invalid record.
    if invalid == "at-limit":
        sibling_value["payload"] = "private-invalid-json"
        padding = 32768 - len(json.dumps(sibling_value).encode("utf-8"))
        sibling_value["payload"] = "private-invalid-json" + "x" * padding
    sibling_path = sibling_bridge / f"lifecycle-{sibling_id}.json"
    sibling_path.write_text(json.dumps(sibling_value))
    if invalid == "at-limit":
        assert sibling_path.stat().st_size == 32768
    destination = tmp_path / "pytest-base" / "resilience-diagnostics" / "lab-0.json"
    lab.write_diagnostics(destination)
    payload = json.loads(destination.read_text())
    assert payload["events"][0]["pid"] == 123
    assert payload["observations"] == [
        {"wall": 1.0, "source": "stream", "status": "running", "session_id": session_id}
    ]
    native = payload["native_lifecycle"]
    assert native["records"] == [
        {
            "terminal_instance_id": "d" * 32,
            "launch_id": sibling_id,
            "events": [{"event_name": "Stop", "recorded_at": 2.0}],
        }
    ]
    assert all(record["launch_id"] != launch_id for record in native["records"])
    assert native["candidates"] == 2
    assert native["rejected"] == 1
    assert native["omitted"] == 0
    assert "private-invalid-json" not in destination.read_text()
    assert source.read_text() == json.dumps(value)


def _status_log_line(wall: float, session_id: str = "a" * 32, **fields: object) -> str:
    values = {
        "status": "running",
        "source": "status_file",
        "replay": True,
        "raw": "busy",
        "statusUpdatedAt": 1000,
        "updatedAt": 2000,
        **fields,
    }
    stamp = datetime.fromtimestamp(wall, tz=UTC).astimezone().strftime("%m-%d %H:%M:%S.%f")[:-3]
    return (
        f"INFO  {stamp} runner.resource_registry _publish | "
        f"Claude native status published: session={session_id} "
        + " ".join(f"{key}={value}" for key, value in values.items())
        + " token=private-content-must-stay-local\n"
    )


@pytest.mark.parametrize("passed", [False, True])
def test_failure_report_projects_and_caps_runner_status_publications(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, passed: bool
) -> None:
    base = datetime(2026, 12, 4, 12, tzinfo=UTC).timestamp()
    lab = Lab.__new__(Lab)
    lab.root = tmp_path / "working"
    lab.events = EventLog()
    lab.observer = None
    lab._stop_started = False
    log = lab.root / "data" / "logs" / "runner" / "runner-test.log"
    log.parent.mkdir(parents=True)
    log.write_text(
        _status_log_line(base - 1)
        + "".join(_status_log_line(base + 12 + i / 1000, updatedAt=2000 + i) for i in range(55))
        + _status_log_line(base + 13, "b" * 32)
        + _status_log_line(base + 14, raw="private-content-must-stay-local")
        + _status_log_line(base + 14, source="private-content-must-stay-local")
        + _status_log_line(base + 14, status="private-content-must-stay-local")
        + _status_log_line(base + 14, statusUpdatedAt=2**63)
        + _status_log_line(base + 14, replay="private-content-must-stay-local")
        + _status_log_line(base + 14, updatedAt="NaN")
        + _status_log_line(base + 31)
    )
    watcher = SessionWatcher("http://example.test", "a" * 32)
    watcher.observations = [
        Observation(base, "stream", "idle"),
        Observation(base + 30, "stream", "running"),
    ]
    lab.status_publications = Mock(wraps=lab.status_publications)
    monkeypatch.setattr(report_module, "time", SimpleNamespace(time=lambda: base + 15))
    monkeypatch.setenv(report_module.REPORT_DIR_ENV, str(tmp_path / "reports"))
    report = ScenarioReport("Status evidence", {}, started=base)
    report.check("status_settles_idle", passed, "status=running" if not passed else "")
    publications = report.attach(watcher, lab)
    if passed:
        report.require()
        lab.status_publications.assert_not_called()
        assert report.timeline == watcher.describe(base)
        assert publications == []
    else:
        assert len(publications) == 40
        assert [row["updatedAt"] for row in publications] == list(range(2015, 2055))
        assert [row["wall"] for row in publications] == pytest.approx(
            [base + 12 + i / 1000 for i in range(15, 55)]
        )
        assert all(
            set(row)
            == {"wall", "status", "source", "replay", "raw", "statusUpdatedAt", "updatedAt"}
            for row in publications
        )
        assert (
            "source=status_file replay=True raw=busy statusUpdatedAt=1000 updatedAt=2054"
            in report.timeline
        )
        with pytest.raises(AssertionError, match="broke 1 expectation") as error:
            report.require()
        assert "Runner status publications" in str(error.value)
        assert "private-content" not in str(error.value)
        lab.events.emit(
            "observer",
            "timeline",
            session_id=watcher.session_id,
            observations=[],
            status_publications=[
                {**row, "payload": "private-content-must-stay-local"} for row in publications
            ],
        )
        destination = tmp_path / "diagnostics.json"
        lab.write_diagnostics(destination)
        assert json.loads(destination.read_text())["status_publications"] == publications
        assert "private-content" not in destination.read_text()
    payload = json.loads(next((tmp_path / "reports").glob("*.json")).read_text())
    assert set(payload) == {
        "scenario",
        "params",
        "checks",
        "timeline",
        "lab_root",
        "videos",
        "started",
        "failures",
    }
    markdown = next((tmp_path / "reports").glob("*.md")).read_text()
    assert ("Runner status publications" in markdown) is (not passed)
    assert "private-content" not in markdown


def test_codex_steps_keep_only_recognized_parts_of_the_runner_log(tmp_path: Path) -> None:
    turn = "01a2cf1b-6a94-7fb1-9dc2-b3a13e191530"
    secret = "private-content-must-stay-local"
    messages = [
        f"codex_native_delivery_attempt {secret}",
        f"Codex native started turn: turn_id={turn} {secret}",
        f"Codex native started turn: turn_id={secret}",
        "Codex forwarder publishing turn status: source=turn/completed "
        f"turn_id={turn} status=idle",
        f"Codex forwarder observed completed item: turn_id={turn} item_type={secret}",
        f"Codex native turn injection failed: {secret}",
        f"HTTP Request: POST http://example.test/{secret}",
    ]
    lab = Lab.__new__(Lab)
    lab.root = tmp_path
    log = tmp_path / "data" / "logs" / "runner" / "runner-test.log"
    log.parent.mkdir(parents=True)
    stamp = "01-01 02:36:50.197"
    log.write_text("".join(f"INFO  {stamp} a.logger  a_function | {text}\n" for text in messages))
    assert lab.codex_steps() == [
        f"{stamp} codex_native_delivery_attempt",
        f"{stamp} Codex native started turn {turn}",
        f"{stamp} Codex native started turn",
        f"{stamp} Codex forwarder publishing turn status {turn} status=idle",
        f"{stamp} Codex forwarder observed completed item {turn}",
        f"{stamp} Codex native turn injection failed",
    ]


@pytest.mark.parametrize("stop_available", [True, False])
@pytest.mark.parametrize("year_boundary", [True, False])
def test_status_publications_include_bounded_history_before_completion(
    tmp_path: Path, stop_available: bool, year_boundary: bool
) -> None:
    base = (
        datetime(2027, 1, 1).astimezone().timestamp() - 20
        if year_boundary
        else datetime(2026, 12, 4, 12, tzinfo=UTC).timestamp()
    )
    lab = Lab.__new__(Lab)
    lab.root = tmp_path / "working"
    log = lab.root / "data" / "logs" / "runner" / "runner-test.log"
    log.parent.mkdir(parents=True)
    times = [base + n for n in (-21, -19, 9, 10.5, 12.5, 20.5, 31)]
    if year_boundary:
        first_stamp, last_stamp = (
            datetime.fromtimestamp(wall, tz=UTC).astimezone() for wall in (times[0], times[-1])
        )
        assert first_stamp.year != last_stamp.year
    log.write_text(
        "".join(
            _status_log_line(
                wall, source="osc", raw="working", statusUpdatedAt=None, updatedAt=None
            )
            for wall in times
        )
    )
    bridge = lab.root / "t" / "omnigent-123" / "claude-native" / ("b" * 32)
    bridge.mkdir(parents=True)
    launch_id = "c" * 32
    (bridge / f"lifecycle-{launch_id}.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "terminal_instance_id": "d" * 32,
                "launch_id": launch_id,
                "launch_session_id": "a" * 32,
                "events": [
                    {"event_name": "Stop", "recorded_at": base + n}
                    for n in ([10, 20] if stop_available else [20])
                ],
            }
        )
    )
    observations = [
        Observation(base + n, "stream", "idle" if n in (12, 21) else "running")
        for n in (-40, 1, 12, 21, 30)
    ]
    rows = lab.status_publications("a" * 32, observations, base + 15)
    # The window starts 30 seconds before the last completion preceding the failure.
    expected = times[1:6] if stop_available else times[2:6]
    assert [row["wall"] for row in rows] == expected
    assert all(row["source"] == "osc" and row["replay"] is True for row in rows)
    assert all(row["statusUpdatedAt"] is None and row["updatedAt"] is None for row in rows)


@pytest.mark.parametrize("invalid", ["file-link", "directory-link", "hardlink", "nonregular"])
def test_status_publications_reject_linked_or_nonregular_logs(
    tmp_path: Path, invalid: str
) -> None:
    base = datetime(2026, 12, 4, 12, tzinfo=UTC).timestamp()
    lab = Lab.__new__(Lab)
    lab.root = tmp_path / "working"
    parent = lab.root / "data" / "logs" / "runner"
    parent.mkdir(parents=True)
    path = parent / "runner-test.log"
    outside = tmp_path / "outside"
    outside.mkdir()
    source = outside / path.name
    source.write_text(_status_log_line(base + 12, updatedAt=9999))
    if invalid == "file-link":
        path.symlink_to(source)
    elif invalid == "directory-link":
        parent.rmdir()
        parent.symlink_to(outside, target_is_directory=True)
    elif invalid == "hardlink":
        path.hardlink_to(source)
    else:
        path.mkdir()
    healthy = lab.root / "logs" / "runner-process.log"
    healthy.parent.mkdir()
    healthy.write_text(_status_log_line(base + 12))
    rows = lab.status_publications(
        "a" * 32,
        [Observation(base, "stream", "idle"), Observation(base + 30, "stream", "running")],
        base + 15,
    )
    assert [row["updatedAt"] for row in rows] == [2000]


def test_status_log_tail_rejects_an_ancestor_swapped_before_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "working"
    ancestor = root / "logs"
    ancestor.mkdir(parents=True)
    log = ancestor / "runner.log"
    log.write_text("inside the lab\n")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / log.name).write_text("outside the lab\n")
    real_open = lab_module.os.open
    opened: list[int] = []
    swapped = False

    def swap_before_open(path, flags, mode=0o777, *, dir_fd=None):
        nonlocal swapped
        if not swapped and (path == log or (path == "logs" and dir_fd is not None)):
            ancestor.rename(root / "original-logs")
            ancestor.symlink_to(outside, target_is_directory=True)
            swapped = True
        descriptor = real_open(path, flags, mode, dir_fd=dir_fd)
        opened.append(descriptor)
        return descriptor

    monkeypatch.setattr(lab_module.os, "open", swap_before_open)
    rows = lab_module._status_log_tail(log, root)
    assert swapped
    assert rows == []
    assert opened
    for descriptor in opened:
        with pytest.raises(OSError):
            lab_module.os.fstat(descriptor)


def test_status_publications_bound_log_reads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    base = datetime(2026, 12, 4, 12, tzinfo=UTC).timestamp()
    lab = Lab.__new__(Lab)
    lab.root = tmp_path / "working"
    log = lab.root / "logs" / "runner-process.log"
    log.parent.mkdir(parents=True)
    log.write_text(
        _status_log_line(base + 2) + "private-content" * 1000 + "\n" + _status_log_line(base + 12)
    )
    monkeypatch.setattr(lab_module, "_STATUS_LOG_TAIL_BYTES", 512)
    rows = lab.status_publications(
        "a" * 32,
        [Observation(base, "stream", "idle"), Observation(base + 30, "stream", "running")],
        base + 15,
    )
    assert [row["wall"] for row in rows] == [base + 12]


@pytest.mark.parametrize("failed", [False, True])
def test_scenario_retains_uncompressed_observation_history(
    monkeypatch: pytest.MonkeyPatch,
    failed: bool,
) -> None:
    watcher = SessionWatcher("http://example.test", "conv_" + "a" * 32)
    watcher.observations = [
        Observation(wall=10.0, source="snapshot", status="running"),
        Observation(wall=11.0, source="snapshot", status="running"),
    ]
    monkeypatch.setattr(SessionWatcher, "start", lambda self: self)
    monkeypatch.setattr(SessionWatcher, "stop", lambda self: None)
    monkeypatch.setattr(_contract, "SessionWatcher", lambda *_: watcher)
    monkeypatch.setattr(_contract, "_start_recorder", lambda *_: None)
    publications = [
        {
            "wall": 10.5,
            "status": "running",
            "source": "osc",
            "replay": True,
            "raw": "working",
            "statusUpdatedAt": None,
            "updatedAt": None,
        }
    ]
    lab = SimpleNamespace(
        server_url="http://example.test",
        root=Path("synthetic-lab"),
        events=EventLog(),
        status_publications=Mock(return_value=publications),
    )
    report = ScenarioReport("Observation history", {}, started=0)
    with _contract.observe(lab, SimpleNamespace(session_id=watcher.session_id), report):
        report.check("status_settles_idle", not failed)
    timeline = lab.events.events(source="observer", kind="timeline")
    assert len(timeline) == 1
    assert [entry["wall"] for entry in timeline[0].fields["observations"]] == [10.0, 11.0]
    if failed:
        assert timeline[0].fields["status_publications"] == publications
        assert "source=osc replay=True raw=working" in report.timeline
    else:
        lab.status_publications.assert_not_called()
        assert "status_publications" not in timeline[0].fields


def test_status_publication_error_preserves_original_failure_and_timeline(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    watcher = SessionWatcher("http://example.test", "a" * 32)
    watcher.observations = [Observation(10.0, "stream", "running")]
    monkeypatch.setattr(watcher, "start", lambda: watcher)
    monkeypatch.setattr(watcher, "stop", lambda: None)
    monkeypatch.setattr(_contract, "SessionWatcher", lambda *_: watcher)
    monkeypatch.setattr(_contract, "_start_recorder", lambda *_: None)
    monkeypatch.setenv(report_module.REPORT_DIR_ENV, str(tmp_path / "reports"))
    lab = SimpleNamespace(
        server_url="http://example.test",
        root=tmp_path,
        events=EventLog(),
        status_publications=Mock(side_effect=OSError("private-diagnostic-error")),
    )
    report = ScenarioReport("Diagnostic failure", {}, started=0)
    with pytest.raises(AssertionError, match="original scenario failure"):
        with _contract.observe(lab, SimpleNamespace(session_id=watcher.session_id), report):
            report.check("status_settles_idle", False, "original expectation failure")
            raise AssertionError("original scenario failure")
    timeline = lab.events.events(source="observer", kind="timeline")
    assert len(timeline) == 1
    assert timeline[0].fields["observations"][0]["status"] == "running"
    assert "status_publications" not in timeline[0].fields
    assert watcher.describe(0) in report.timeline
    assert "No status publications were available" in report.timeline
    with pytest.raises(AssertionError, match="original expectation failure") as error:
        report.require()
    assert "private-diagnostic-error" not in str(error.value)
    lab.status_publications.assert_called_once()


@pytest.mark.parametrize(
    "invalid",
    [
        {"source": []},
        {"raw": {}},
        {"replay": "True"},
        {"updatedAt": True},
        {"statusUpdatedAt": -1},
        {"updatedAt": float("nan")},
        {"wall": float("nan")},
        {"status": "private-content-must-stay-local"},
    ],
)
def test_status_publication_artifact_rejects_unsafe_values(invalid: dict[str, object]) -> None:
    fields = {
        "wall": 10.0,
        "status": "running",
        "source": "osc",
        "replay": True,
        "raw": "working",
        "statusUpdatedAt": None,
        "updatedAt": None,
    }
    assert lab_module._status_publication_fields({**fields, **invalid}) is None
