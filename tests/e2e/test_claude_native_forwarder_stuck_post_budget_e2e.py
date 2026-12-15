"""E2E: the Claude-native forwarder gives up a post the server keeps failing, but not in outages.

Drives a real server, a real claude-native parent session and the forwarder loop runners run
(``forward_claude_transcript_to_session``) as its own process, through in-test doors, with the
forwarder's retry budget shortened by ``OMNIGENT_NATIVE_POST_RETRY_BUDGET_S``.

- A sub-agent start the server fails forever, while the parent keeps working, is given up after
  the budget: kept in the dead-letter file and logged once. A restarted forwarder tries it again.
- A transcript line that fails through an outage longer than the budget still lands, whether the
  server flaps once as it recovers or the outage began just after another post got through.
"""

from __future__ import annotations

import itertools
import json
import subprocess
import sys
import threading
import time
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import httpx
import pytest

from tests._helpers.live_server import (
    isolated_local_server,
    isolated_process_env,
    terminate_process,
)
from tests._helpers.native_bridge import isolated_subprocess_bridge_root
from tests._helpers.native_session import create_native_session

pytestmark = pytest.mark.min_runner_version("0.26.0")

_http = httpx.Client(trust_env=False, timeout=30.0)
_SUBAGENT_ID = "b8d2f3a41c5e6f708"
_BUDGET_S = 20
# How long the forwarder runs after the start first fails. Its backoff is capped at 30 s, so
# a forwarder that keeps retrying posts at least twice in the last minute.
_WATCH_S = 135.0
# Only the time between the start's failures in which another post got through counts toward
# the budget; with a parent line every 2 s, nearly all of it does. So the budget runs out by
# the failure after 20 s of failing, one capped backoff (30 s) at most later.
_QUIET_FROM_S = 75.0
# The parent's activity while the start is stuck: a new transcript line this often.
_PARENT_LINE_EVERY_S = 2.0
_FIRST_FAILURE_TIMEOUT_S = 60.0
_HOP_HEADERS = {"connection", "content-length", "transfer-encoding", "keep-alive", "host"}
_GIVE_UP_LOG = "Dropping claude-native sub-agent"

_FORWARDER_BOOTSTRAP = """\
import asyncio
import sys
from pathlib import Path

from omnigent.harnesses.claude_native.forwarder import forward_claude_transcript_to_session

asyncio.run(
    forward_claude_transcript_to_session(
        base_url=sys.argv[1],
        headers={},
        session_id=sys.argv[2],
        bridge_dir=Path(sys.argv[3]),
        agent_name="claude",
        start_at_end=False,
        poll_interval_s=0.25,
    )
)
"""


class _Door:
    """Forward every request to the server, but fail one sub-agent's start with 500.

    Until :meth:`heal`, each ``external_subagent_start`` for that sub-agent is answered with a
    500 and recorded with its arrival time; everything else goes to the server unchanged.
    """

    def __init__(self, origin: str, failing_subagent: str) -> None:
        self._origin = origin
        self._failing = failing_subagent
        self._upstream = httpx.Client(trust_env=False, timeout=60.0)
        self._lock = threading.Lock()
        self.failed_starts: list[float] = []
        # Arrival times of that sub-agent's starts the server accepted after heal().
        self.accepted_starts: list[float] = []
        # Arrival times of every other event POST the server accepted.
        self.accepted_events: list[float] = []
        self._healed = False
        door = self

        class _Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                door._relay(self)

            do_POST = do_PUT = do_PATCH = do_DELETE = do_GET

            def log_message(self, format: str, *args: object) -> None:
                pass

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self._server.daemon_threads = True
        self.url = f"http://127.0.0.1:{self._server.server_address[1]}"
        threading.Thread(target=self._server.serve_forever, daemon=True).start()

    def _is_failing_start(self, handler: BaseHTTPRequestHandler, body: bytes) -> bool:
        if handler.command != "POST" or not handler.path.endswith("/events") or not body:
            return False
        try:
            event = json.loads(body)
        except ValueError:
            return False
        data = event.get("data") if isinstance(event, dict) else None
        return (
            isinstance(event, dict)
            and event.get("type") == "external_subagent_start"
            and isinstance(data, dict)
            and data.get("subagent_id") == self._failing
        )

    def heal(self) -> None:
        """Let the sub-agent's start through to the server from now on."""
        with self._lock:
            self._healed = True

    def _relay(self, handler: BaseHTTPRequestHandler) -> None:
        body = handler.rfile.read(int(handler.headers.get("content-length") or 0))
        is_start = self._is_failing_start(handler, body)
        with self._lock:
            fail = is_start and not self._healed
            if fail:
                self.failed_starts.append(time.monotonic())
        if fail:
            payload = json.dumps({"detail": "Internal Server Error"}).encode()
            handler.send_response(500)
            handler.send_header("content-type", "application/json")
            handler.send_header("content-length", str(len(payload)))
            handler.end_headers()
            handler.wfile.write(payload)
            return
        headers = {k: v for k, v in handler.headers.items() if k.lower() not in _HOP_HEADERS}
        response = self._upstream.request(
            handler.command, self._origin + handler.path, headers=headers, content=body
        )
        if is_start and response.is_success:
            with self._lock:
                self.accepted_starts.append(time.monotonic())
        elif (
            handler.command == "POST" and handler.path.endswith("/events") and response.is_success
        ):
            with self._lock:
                self.accepted_events.append(time.monotonic())
        handler.send_response(response.status_code)
        for name, value in response.headers.items():
            if name.lower() not in _HOP_HEADERS:
                handler.send_header(name, value)
        handler.send_header("content-length", str(len(response.content)))
        handler.end_headers()
        handler.wfile.write(response.content)

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._upstream.close()


def _write_claude_transcript(root: Path) -> Path:
    """Write a parent transcript and one top-level sub-agent, as Claude Code lays them out."""
    transcript = root / "projects" / "-work" / "7e2f8b01.jsonl"
    subagents = transcript.parent / transcript.stem / "subagents"
    subagents.mkdir(parents=True)
    transcript.write_text("", encoding="utf-8")
    meta = {
        "agentType": "Explore",
        "description": "Map the repository layout",
        "toolUseId": "toolu_t2184_explore",
        "spawnDepth": 1,
    }
    (subagents / f"agent-{_SUBAGENT_ID}.meta.json").write_text(json.dumps(meta), encoding="utf-8")
    (subagents / f"agent-{_SUBAGENT_ID}.jsonl").write_text("", encoding="utf-8")
    return transcript


def _append_parent_line(transcript: Path, index: int) -> None:
    """Append one assistant line to the parent transcript, as Claude Code would."""
    marker = f"t2184-parent-{index:02d}"
    line = {
        "type": "assistant",
        "uuid": f"a-{marker}",
        "message": {"role": "assistant", "content": [{"type": "text", "text": marker}]},
    }
    with transcript.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(line) + "\n")


def _bridge_dir(path: Path, transcript: Path) -> Path:
    """A fresh bridge directory whose hooks have reported *transcript*."""
    path.mkdir(mode=0o700)
    (path / "state.json").write_text(json.dumps({"transcript_path": str(transcript)}))
    return path


@contextmanager
def _forwarder(
    server_url: str,
    session_id: str,
    bridge_dir: Path,
    home: Path,
    tmp_root: Path,
    budget_s: int = _BUDGET_S,
    extra_env: Mapping[str, str] | None = None,
) -> Iterator[Path]:
    home.mkdir(exist_ok=True)
    env = isolated_process_env(
        home,
        {
            "TMPDIR": str(tmp_root),
            "OMNIGENT_NATIVE_POST_RETRY_BUDGET_S": str(budget_s),
            **(extra_env or {}),
        },
        None,
    )
    log_path = bridge_dir.parent / f"{bridge_dir.name}-forwarder.log"
    with log_path.open("wb") as log:
        proc = subprocess.Popen(
            [sys.executable, "-c", _FORWARDER_BOOTSTRAP, server_url, session_id, str(bridge_dir)],
            env=env,
            stdout=log,
            stderr=subprocess.STDOUT,
        )
    try:
        yield log_path
    finally:
        terminate_process(proc)


def _dead_letters(bridge_dir: Path) -> list[dict[str, object]]:
    path = bridge_dir / "dead_letter.jsonl"
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


@pytest.mark.timeout(300)
def test_forwarder_stops_reposting_a_start_the_server_keeps_failing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A sub-agent start that fails with 500 forever is given up after the retry budget.

    The forwarder retries it while the 20 s budget lasts, then stops re-posting it, keeps it
    in the dead-letter file and logs one error.
    """
    transcript = _write_claude_transcript(tmp_path / "claude")
    with (
        isolated_subprocess_bridge_root(monkeypatch) as bridge_root,
        isolated_local_server(tmp_path / "server") as base_url,
    ):
        door = _Door(base_url, _SUBAGENT_ID)
        try:
            parent_id = str(create_native_session(_http, base_url, harness="claude")["session_id"])
            bridge = _bridge_dir(bridge_root / "launch", transcript)
            tmp_root = bridge_root.parent.parent
            home = tmp_path / "runner-home"
            with _forwarder(door.url, parent_id, bridge, home, tmp_root) as log:
                first_deadline = time.monotonic() + _FIRST_FAILURE_TIMEOUT_S
                while not door.failed_starts and time.monotonic() < first_deadline:
                    time.sleep(0.2)
                # Watch for the same time after the first failure, however late it came.
                watch_end = (
                    door.failed_starts[0] + _WATCH_S if door.failed_starts else time.monotonic()
                )
                index = 0
                while time.monotonic() < watch_end:
                    _append_parent_line(transcript, index)
                    index += 1
                    time.sleep(min(_PARENT_LINE_EVERY_S, max(0.0, watch_end - time.monotonic())))
            starts = list(door.failed_starts)
            accepted = list(door.accepted_events)
            log_text = log.read_text(errors="replace")
            dead = [
                letter
                for letter in _dead_letters(bridge)
                if letter.get("event_type") == "external_subagent_start"
            ]
        finally:
            door.close()

    assert starts, "the forwarder never posted the sub-agent's start, so the test didn't run"
    since_first = [round(at - starts[0], 1) for at in starts]
    gaps = [round(later - earlier, 1) for earlier, later in itertools.pairwise(starts)]
    late = [at for at in since_first if at >= _QUIET_FROM_S]
    accepted_after = [round(at - starts[0], 1) for at in accepted if at > starts[0]]
    give_ups = log_text.count(_GIVE_UP_LOG)
    diagnostics = (
        f"\nfailed starts at {since_first} s (gaps {gaps} s); other accepted event posts at "
        f"{accepted_after} s; dead letters {dead}; give-up log lines {give_ups}"
        f"\n--- forwarder log tail\n{log_text[-3000:]}"
    )
    print(diagnostics)

    # Positive evidence: the forwarder retried the failing start while the budget lasted, and
    # the parent's other posts kept reaching the server, so only that start was stuck.
    assert len(starts) >= 3, "the forwarder didn't retry the failing start" + diagnostics
    assert len(accepted_after) >= 2, (
        "the parent's transcript lines didn't reach the server while the start was failing"
        + diagnostics
    )

    failures = []
    if late:
        failures.append(
            f"the forwarder still re-posted the failing start {len(late)} time(s) "
            f"{_QUIET_FROM_S:.0f} s or more after the first failure, past its {_BUDGET_S} s "
            "budget: it never gives up"
        )
    if len(dead) != 1 or dead[0].get("http_status") != 500:
        failures.append(
            "the failing start wasn't kept in the dead-letter file exactly once with its 500"
        )
    if give_ups != 1:
        failures.append(f"expected one error naming the dropped sub-agent, found {give_ups}")
    assert not failures, "\n".join(failures) + diagnostics


# The outage scenarios: every write fails for twice the budget, around one transcript line.
_OUTAGE_BUDGET_S = 45
_OUTAGE_S = 90.0
_OUTAGE_WATCH_S = 240.0
# A line still failing past the budget with nothing else getting through retries in the slow
# lane; shorten it like the budget so the line lands within the watch. Older forwarders ignore it.
_OUTAGE_IDLE_RETRY_ENV = {"OMNIGENT_NATIVE_POST_IDLE_RETRY_S": "30"}
_FLAPPING_LINE = "t2184-outage-L1"


class _LineDoor:
    """Relay to the server, answering writes with 500 as the scenario's rule says.

    It logs each failed write and each accepted event post, and whether it was the line.
    """

    def __init__(self, origin: str) -> None:
        self._origin = origin
        self._upstream = httpx.Client(trust_env=False, timeout=60.0)
        self._lock = threading.Lock()
        self._first_write_at: float | None = None
        self._others_accepted = 0
        # (seconds since the first write, what it was, the status answered)
        self.events: list[tuple[float, str, int]] = []
        door = self

        class _Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                door._relay(self)

            do_POST = do_PUT = do_PATCH = do_DELETE = do_GET

            def log_message(self, format: str, *args: object) -> None:
                pass

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self._server.daemon_threads = True
        self.url = f"http://127.0.0.1:{self._server.server_address[1]}"
        threading.Thread(target=self._server.serve_forever, daemon=True).start()

    def _fail(self, at: float, is_line: bool) -> str | None:
        """Return a tag to answer this write with 500, or ``None`` to relay it."""
        raise NotImplementedError

    def _note_other_accepted(self, at: float) -> None:
        """Note that an event post other than the line got through."""
        self._others_accepted += 1

    def _relay(self, handler: BaseHTTPRequestHandler) -> None:
        body = handler.rfile.read(int(handler.headers.get("content-length") or 0))
        now = time.monotonic()
        write = handler.command != "GET"
        is_line = _FLAPPING_LINE.encode() in body
        tag = None
        with self._lock:
            if write and self._first_write_at is None:
                self._first_write_at = now
            at = round(now - (self._first_write_at or now), 2)
            if write:
                tag = self._fail(at, is_line)
            if tag:
                self.events.append((at, tag, 500))
        if tag:
            payload = json.dumps({"detail": "Internal Server Error"}).encode()
            handler.send_response(500)
            handler.send_header("content-type", "application/json")
            handler.send_header("content-length", str(len(payload)))
            handler.end_headers()
            handler.wfile.write(payload)
            return
        headers = {k: v for k, v in handler.headers.items() if k.lower() not in _HOP_HEADERS}
        response = self._upstream.request(
            handler.command, self._origin + handler.path, headers=headers, content=body
        )
        if write and handler.path.endswith("/events"):
            with self._lock:
                if response.is_success and not is_line:
                    self._note_other_accepted(at)
                label = "line-accepted" if is_line else "other-accepted"
                self.events.append((at, label, response.status_code))
        handler.send_response(response.status_code)
        for name, value in response.headers.items():
            if name.lower() not in _HOP_HEADERS:
                handler.send_header(name, value)
        handler.send_header("content-length", str(len(response.content)))
        handler.end_headers()
        handler.wfile.write(response.content)

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._upstream.close()


class _OutageThenFlapDoor(_LineDoor):
    """Fail every write for the outage, then let all through but fail the line once more.

    After the outage, the line keeps failing until another event post has got through, so the
    forwarder has seen the server recover. The line's next post is answered with 500 one last
    time, as a recovering server can flap.
    """

    flapped = False

    def _fail(self, at: float, is_line: bool) -> str | None:
        if at < _OUTAGE_S:
            return "outage-line" if is_line else "outage"
        if is_line and not self.flapped:
            if self._others_accepted:
                self.flapped = True
                return "line-flap-after-recovery"
            return "line-before-recovery"
        return None


class _RaggedOnsetDoor(_LineDoor):
    """Fail the line as the trouble begins, let another post through, then fail every write.

    Every write fails until the line has failed once. Then only the line fails, until another
    event post gets through, and from then every write fails for the outage, as a server can
    degrade raggedly. After the outage, all writes get through.
    """

    line_failed = False
    # Seconds from the first write to the post that got through just before the outage.
    outage_from: float | None = None

    def _note_other_accepted(self, at: float) -> None:
        super()._note_other_accepted(at)
        if self.line_failed and self.outage_from is None:
            self.outage_from = at

    def _fail(self, at: float, is_line: bool) -> str | None:
        if self.outage_from is None:
            if is_line:
                self.line_failed = True
                return "line-before-outage"
            return None if self.line_failed else "before-the-line"
        if at - self.outage_from < _OUTAGE_S:
            return "outage-line" if is_line else "outage"
        return None


def _run_line_scenario[DoorT: _LineDoor](
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, door_type: type[DoorT]
) -> tuple[DoorT, bool, list[tuple[float, str, int]], list[dict[str, object]], str]:
    """Forward a transcript holding only the line through a *door_type* door, until it lands.

    :returns: The door, whether the line reached the server, the door's events, the
        line's dead letters, and the diagnostics to print.
    """
    transcript = _write_claude_transcript(tmp_path / "claude")
    line = {
        "type": "assistant",
        "uuid": f"a-{_FLAPPING_LINE}",
        "message": {"role": "assistant", "content": [{"type": "text", "text": _FLAPPING_LINE}]},
    }
    transcript.write_text(json.dumps(line) + "\n", encoding="utf-8")
    with (
        isolated_subprocess_bridge_root(monkeypatch) as bridge_root,
        isolated_local_server(tmp_path / "server") as base_url,
    ):
        door = door_type(base_url)
        try:
            parent_id = str(create_native_session(_http, base_url, harness="claude")["session_id"])
            bridge = _bridge_dir(bridge_root / "launch", transcript)
            tmp_root = bridge_root.parent.parent
            home = tmp_path / "runner-home"
            with _forwarder(
                door.url,
                parent_id,
                bridge,
                home,
                tmp_root,
                budget_s=_OUTAGE_BUDGET_S,
                extra_env=_OUTAGE_IDLE_RETRY_ENV,
            ) as log:
                deadline = time.monotonic() + _OUTAGE_WATCH_S
                landed = False
                while time.monotonic() < deadline:
                    items = _http.get(
                        f"{base_url}/v1/sessions/{parent_id}/items", params={"limit": 200}
                    )
                    if _FLAPPING_LINE in items.text:
                        landed = True
                        break
                    time.sleep(1.0)
                log_text = log.read_text(errors="replace")
            events = list(door.events)
            dead = [d for d in _dead_letters(bridge) if _FLAPPING_LINE in json.dumps(d)]
        finally:
            door.close()
    timeline = "\n".join(
        f"  +{at:7.2f}s {tag} {status}" for at, tag, status in events if tag != "outage"
    )
    diagnostics = (
        f"\nevent-post timeline:\n{timeline}\ndead letters for the line: {dead}"
        f"\n--- forwarder log tail\n{log_text[-2500:]}"
    )
    print(diagnostics)
    return door, landed, events, dead, diagnostics


def _assert_the_line_landed(
    landed: bool, dead: list[dict[str, object]], diagnostics: str, cause: str
) -> None:
    failures = []
    if not landed:
        failures.append(
            f"the line never reached the server within {_OUTAGE_WATCH_S:.0f} s: {cause}"
        )
    if dead:
        failures.append(
            f"the line was dead-lettered: {dead[0].get('reason')!r}, "
            f"http_status {dead[0].get('http_status')}"
        )
    assert not failures, "\n".join(failures) + diagnostics


@pytest.mark.timeout(420)
def test_a_failure_after_a_long_outage_does_not_drop_a_transcript_line(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An outage longer than the budget doesn't count toward it, so a line that flaps once
    after the server recovers is retried until it lands, not dropped.
    """
    door, landed, events, dead, diagnostics = _run_line_scenario(
        tmp_path, monkeypatch, _OutageThenFlapDoor
    )
    # Positive evidence: the line failed through the outage, and once more after recovery.
    outage_failures = sum(1 for _, tag, _ in events if tag == "outage-line")
    assert outage_failures >= 2, "the line wasn't retried through the outage" + diagnostics
    assert door.flapped, (
        "the flap after recovery never happened, so the test didn't run" + diagnostics
    )
    _assert_the_line_landed(landed, dead, diagnostics, "one failure after the outage dropped it")


@pytest.mark.timeout(420)
def test_a_line_failing_as_an_outage_begins_is_not_dropped_during_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An outage that begins just after another post got through doesn't count toward the
    budget either, so a line that started failing as the server degraded isn't dropped during
    the outage, and lands once the server is back.
    """
    door, landed, events, dead, diagnostics = _run_line_scenario(
        tmp_path, monkeypatch, _RaggedOnsetDoor
    )
    # Positive evidence: the line failed, another post got through after that, and then the
    # line kept failing through an outage that outlasted the budget.
    assert any(tag == "line-before-outage" for _, tag, _ in events), (
        "the line never failed before the outage, so the test didn't run" + diagnostics
    )
    assert door.outage_from is not None, (
        "no other post got through after the line failed, so the outage never began" + diagnostics
    )
    outage_failures = sum(1 for _, tag, _ in events if tag == "outage-line")
    assert outage_failures >= 2, "the line wasn't retried through the outage" + diagnostics
    _assert_the_line_landed(landed, dead, diagnostics, "the outage used up its budget")


# How long the restart test's first run goes on before the forwarder is restarted: past the
# budget and one capped backoff, so a forwarder that gives up has done so by then.
_RESTART_FIRST_RUN_S = 75.0
_RESTART_SECOND_RUN_S = 60.0


@pytest.mark.timeout(420)
def test_a_start_given_up_after_its_budget_registers_after_a_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A start given up after its budget isn't parked for good: once the server is fixed, a
    forwarder restarted on the same bridge registers the sub-agent.
    """
    transcript = _write_claude_transcript(tmp_path / "claude")
    with (
        isolated_subprocess_bridge_root(monkeypatch) as bridge_root,
        isolated_local_server(tmp_path / "server") as base_url,
    ):
        door = _Door(base_url, _SUBAGENT_ID)
        try:
            parent_id = str(create_native_session(_http, base_url, harness="claude")["session_id"])
            bridge = _bridge_dir(bridge_root / "launch", transcript)
            tmp_root = bridge_root.parent.parent
            home = tmp_path / "runner-home"
            # First run: the start keeps failing while the parent keeps working.
            with _forwarder(door.url, parent_id, bridge, home, tmp_root) as log:
                first_run_end = time.monotonic() + _RESTART_FIRST_RUN_S
                index = 0
                while time.monotonic() < first_run_end and not _dead_letters(bridge):
                    _append_parent_line(transcript, index)
                    index += 1
                    time.sleep(_PARENT_LINE_EVERY_S)
                first_log = log.read_text(errors="replace")
            failed_in_first_run = len(door.failed_starts)
            given_up = len(_dead_letters(bridge))
            # The server is fixed, and the forwarder restarts on the same bridge.
            door.heal()
            with _forwarder(door.url, parent_id, bridge, home, tmp_root) as log:
                second_run_end = time.monotonic() + _RESTART_SECOND_RUN_S
                while time.monotonic() < second_run_end and not door.accepted_starts:
                    time.sleep(0.5)
                second_log = log.read_text(errors="replace")
            accepted = list(door.accepted_starts)
        finally:
            door.close()

    diagnostics = (
        f"\nfirst run: {failed_in_first_run} failed start(s), {given_up} dead letter(s); "
        f"after the restart: {len(accepted)} accepted start(s)"
        f"\n--- first run log tail\n{first_log[-1500:]}"
        f"\n--- second run log tail\n{second_log[-1500:]}"
    )
    print(diagnostics)
    # Positive evidence: the start kept failing in the first run, and was given up.
    assert failed_in_first_run >= 3, (
        "the start didn't keep failing before the restart" + diagnostics
    )
    assert given_up == 1, "the start wasn't given up before the restart" + diagnostics
    assert accepted, (
        f"after the restart, the forwarder never registered the sub-agent within "
        f"{_RESTART_SECOND_RUN_S:.0f} s: it stayed parked" + diagnostics
    )
