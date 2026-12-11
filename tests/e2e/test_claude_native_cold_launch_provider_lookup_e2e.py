"""E2E latency regression: a cold claude-native launch mustn't wait on its provider lookup.

A runner resolves a claude-native session's launch config before it starts Claude's tmux pane.
With a Databricks provider that resolution is a live lookup: a workspace token plus two model
listings. When the launch starts that lookup itself, the whole lookup sits on the launch's
critical path, between runner init and the tmux launch, on every cold runner (a wake or a
relaunch). Session init knows the agent spec before the launch begins, so the lookup can start
there and run while the rest of init does.

The budget is the lookup time removed from the launch's critical path, measured per launch from
the runner's own log lines: the lookup's duration minus the launch's serial wait on it, from
launch start to lookup done. A launch that starts the lookup itself hides none of it. Measuring
per launch cancels the workspace's latency, which varies from launch to launch.

The test drives the real product: the test server, a real host daemon, and one cold runner per
session, each resolving its launch config against a real workspace. Claude Code itself never
runs: a stub ``claude`` first on the host's ``PATH`` answers the host's version probe, records
the model pins its launch received, and idles in the pane. Runner init → tmux launch is printed
for each launch as the benchmark.

Opt-in live test: it needs a signed-in Databricks CLI profile for a workspace that serves Claude
through its AI gateway. Set:

* ``OMNIGENT_E2E_LIVE_PROVIDER_HOME``: a directory copied into the host's ``HOME``. It holds the
  CLI profile (``.databrickscfg``), the CLI's OAuth cache, and the gateway state the provider
  reads for that workspace.
* ``OMNIGENT_E2E_LIVE_PROVIDER_PROFILE``: the profile name.
* ``OMNIGENT_E2E_LIVE_PROVIDER_HOST``: the workspace URL the profile must resolve to. The test
  refuses to run against any other host.
* ``DATABRICKS_CLI_PATH`` (optional): a Databricks CLI binary the test puts first on the host's
  ``PATH``, for machines whose ``databricks`` on ``PATH`` is a wrapper the SDK can't use.

Each launch costs one token and two listings on that workspace.
"""

from __future__ import annotations

import configparser
import json
import os
import re
import shutil
import statistics
import uuid
from dataclasses import asdict, dataclass
from pathlib import Path

import httpx
import pytest

from tests._helpers.host import isolated_host
from tests._helpers.polling import poll_until
from tests.e2e.test_host_claude_native_e2e import _claude_native_agent_id

_PROVIDER_HOME = os.environ.get("OMNIGENT_E2E_LIVE_PROVIDER_HOME", "")
_PROVIDER_PROFILE = os.environ.get("OMNIGENT_E2E_LIVE_PROVIDER_PROFILE", "")
_PROVIDER_HOST = os.environ.get("OMNIGENT_E2E_LIVE_PROVIDER_HOST", "").rstrip("/")

pytestmark = [
    pytest.mark.skipif(
        not (_PROVIDER_HOME and _PROVIDER_PROFILE and _PROVIDER_HOST),
        reason=(
            "live provider test: set OMNIGENT_E2E_LIVE_PROVIDER_HOME, "
            "OMNIGENT_E2E_LIVE_PROVIDER_PROFILE and OMNIGENT_E2E_LIVE_PROVIDER_HOST"
        ),
    ),
    pytest.mark.timeout(1800),
]

# Cold launches per run, after one warmup launch that isn't measured. Each is a fresh session
# on a fresh runner.
_WARMUP = 1
_LAUNCHES = 6
# The median lookup time each launch must have off its critical path.
_MIN_HIDDEN_MS = 100.0

_STUB_RECORD = ".claude-stub-launch.env"
_STUB = """#!/usr/bin/env bash
# Stand-in for the Claude CLI: no Claude Code process, model call or network access.
case "${1:-}" in
  --version|-v) echo "2.1.200 (Claude Code)"; exit 0 ;;
  auth) echo '{"loggedIn": true}'; exit 0 ;;
esac
for arg in "$@"; do
  if [ "$arg" = "-p" ] || [ "$arg" = "--print" ]; then exit 1; fi
done
env | grep -E '^ANTHROPIC_(MODEL|DEFAULT_[A-Z]+_MODEL)=' > "@RECORD@.partial"
mv "@RECORD@.partial" "@RECORD@"
exec sleep 600
""".replace("@RECORD@", _STUB_RECORD)

_LOG_TS = re.compile(r"^\S+\s+\d\d-\d\d (\d\d):(\d\d):(\d\d)\.(\d{3})\s")
_INIT_STARTED = "Runner session initialization started"
_INIT_FINISHED = "Runner session initialization finished"
_LAUNCH_STARTED = "Claude terminal auto-create starting"
_LOOKUP_STARTED = "native-claude routing: Databricks"
_LOOKUP_DONE = "native-claude: pinning the token helper"
_LOOKUP_FAILED = "native-claude: live Databricks model discovery failed"
_TMUX_RETURNED = "Claude terminal tmux launch returned"


@dataclass(frozen=True)
class _ColdLaunch:
    session_id: str
    lookup_ms: float
    hidden_ms: float
    init_to_tmux_ms: float
    pins: int


def _profile_host(home: Path, profile: str) -> str:
    config = configparser.ConfigParser()
    config.read(home / ".databrickscfg")
    assert profile in config, f"profile {profile!r} missing from the provider home"
    return config[profile]["host"].rstrip("/")


def _log_seconds(lines: list[str], needle: str) -> float:
    line = next((line for line in lines if needle in line), None)
    assert line is not None, f"runner log has no {needle!r} line:\n" + "\n".join(lines[-40:])
    match = _LOG_TS.match(line)
    assert match is not None, line
    hours, minutes, seconds, millis = (int(part) for part in match.groups())
    return hours * 3600 + minutes * 60 + seconds + millis / 1000


def _cold_launch(
    client: httpx.Client, root: Path, *, agent_id: str, host_id: str, workspace: Path
) -> _ColdLaunch:
    created = client.post(
        "/v1/sessions",
        json={"agent_id": agent_id, "host_id": host_id, "workspace": str(workspace)},
        timeout=120.0,
    )
    created.raise_for_status()
    session_id = str(created.json()["id"])
    lines: list[str] = []

    def initialized() -> bool:
        logs = sorted(root.rglob(f"runner-{session_id}-*.log"))
        if not logs:
            return False
        lines[:] = logs[-1].read_text(errors="replace").splitlines()
        return any(_INIT_FINISHED in line for line in lines)

    try:
        poll_until(initialized, timeout_s=240, interval_s=0.25)
        assert not any(_LOOKUP_FAILED in line for line in lines), "the live provider lookup failed"
        marks = {
            needle: _log_seconds(lines, needle)
            for needle in (_INIT_STARTED, _LAUNCH_STARTED, _LOOKUP_STARTED, _LOOKUP_DONE)
        }
        marks[_TMUX_RETURNED] = _log_seconds(lines, f"{_TMUX_RETURNED}: session={session_id}")
        record = workspace / _STUB_RECORD
        poll_until(record.exists, timeout_s=60)
        pins = [line for line in record.read_text().splitlines() if "=" in line]
    finally:
        deleted = client.delete(f"/v1/sessions/{session_id}", timeout=60.0)
        assert deleted.status_code < 300, deleted.text
    start = marks[_INIT_STARTED]
    # Log stamps carry no date; a run that crosses midnight wraps.
    offsets = {k: (v - start) % 86400 * 1000 for k, v in marks.items()}
    lookup = offsets[_LOOKUP_DONE] - offsets[_LOOKUP_STARTED]
    serial_wait = max(0.0, offsets[_LOOKUP_DONE] - offsets[_LAUNCH_STARTED])
    return _ColdLaunch(
        session_id=session_id,
        lookup_ms=lookup,
        hidden_ms=max(0.0, lookup - serial_wait),
        init_to_tmux_ms=offsets[_TMUX_RETURNED],
        pins=len(pins),
    )


def test_cold_claude_native_launch_hides_its_provider_lookup(
    live_server: str, http_client: httpx.Client, tmp_path: Path
) -> None:
    provider_home = Path(_PROVIDER_HOME)
    assert _profile_host(provider_home, _PROVIDER_PROFILE) == _PROVIDER_HOST, (
        "the provider profile must resolve to OMNIGENT_E2E_LIVE_PROVIDER_HOST"
    )
    root = tmp_path / "host"
    shutil.copytree(provider_home, root / "home", symlinks=True)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    stub = bin_dir / "claude"
    stub.write_text(_STUB)
    stub.chmod(0o755)
    if os.environ.get("DATABRICKS_CLI_PATH"):
        (bin_dir / "databricks").symlink_to(os.environ["DATABRICKS_CLI_PATH"])
    config = {
        "providers": {
            "live": {"kind": "databricks", "profile": _PROVIDER_PROFILE, "default": ["anthropic"]}
        }
    }
    agent_id = _claude_native_agent_id(http_client)
    host_id = uuid.uuid4().hex
    launches = []
    try:
        with isolated_host(
            root,
            live_server,
            env={"PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}"},
            config=config,
            host_id=host_id,
            ready=lambda host: host.wait_online(http_client, timeout=180),
        ):
            for index in range(_WARMUP + _LAUNCHES):
                workspace = tmp_path / f"workspace-{index}"
                workspace.mkdir()
                launches.append(
                    _cold_launch(
                        http_client, root, agent_id=agent_id, host_id=host_id, workspace=workspace
                    )
                )
    finally:
        # Drop the copied provider entries; the runner logs stay for debugging.
        for entry in provider_home.iterdir():
            copied = root / "home" / entry.name
            if copied.is_dir() and not copied.is_symlink():
                shutil.rmtree(copied, ignore_errors=True)
            else:
                copied.unlink(missing_ok=True)

    for launch in launches:
        # The live lookup ran and its result reached the launch: the gateway state in the
        # provider home pins no models, so every pin came from the workspace's listings.
        assert launch.pins, f"{launch.session_id}: the launch received no model pins"
    measured = launches[_WARMUP:]
    hidden = statistics.median(launch.hidden_ms for launch in measured)
    print("COLD_LAUNCHES " + json.dumps([asdict(launch) for launch in measured]))
    hidden_all = ", ".join(f"{launch.hidden_ms:.0f}" for launch in measured)
    init_all = ", ".join(f"{launch.init_to_tmux_ms:.0f}" for launch in measured)
    init_median = statistics.median(launch.init_to_tmux_ms for launch in measured)
    lookup_median = statistics.median(launch.lookup_ms for launch in measured)
    print(
        f"hidden ms: median {hidden:.0f} [{hidden_all}]; "
        f"init→tmux ms: median {init_median:.0f} [{init_all}]; "
        f"lookup ms: median {lookup_median:.0f}"
    )
    assert hidden >= _MIN_HIDDEN_MS, (
        f"cold claude-native launches waited on their whole provider lookup: median "
        f"{hidden:.0f} ms of it was off the critical path, budget {_MIN_HIDDEN_MS:.0f} ms"
    )
