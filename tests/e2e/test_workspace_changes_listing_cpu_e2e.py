"""E2E: a large Changes listing is exact and costs the runner little CPU per entry.

The web Changes panel lists a session's changed and untracked files through
``GET /v1/sessions/{id}/resources/environments/{env}/changes``. The runner
builds that listing on one of its threads while holding the GIL, so the CPU it
spends per entry stalls everything else that runner does: the session's
stream, terminal, approvals and sub-agents. Open tabs refetch the listing after
every batch of edits, so a workspace with thousands of changes pays it again
and again.

A real server, host and the runners the host launches serve two sessions on
one git repository with about 9,500 changes: modified, deleted, renamed,
quoted (spaces and non-ASCII) and untracked files, including whole new
directories. One session's workspace is the repository root, the other a
directory inside it. Each listing must hold exactly the expected entries in
order. Then the runner's own CPU for one listing is compared with this test's
CPU for the least work the reply needs: stat every listed path, build its
record and encode the list as JSON. A ratio, not a time, so a slow CI machine
slows both sides alike.

Run:
    uv run --no-sync pytest tests/e2e/test_workspace_changes_listing_cpu_e2e.py -v -s
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
import pytest

from tests._helpers.host import Host, isolated_host
from tests._helpers.polling import poll_until
from tests.e2e.conftest import lookup_agent_id, upload_agent
from tests.e2e.test_runner_tunnel_rate_limit_messages_e2e import _runner_online, _session

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="reads runner CPU from /proc")

_NESTED = "services/api"
# A listing costs the runner about 4x this test's stat-build-encode pass over
# the same entries; building pathlib paths for every entry costs it about 25x.
_MAX_CPU_RATIO = 10.0
_MEASURED_LISTINGS = 3


@dataclass(frozen=True)
class _Change:
    """One expected entry: a repository-relative path and what the listing reports."""

    path: str
    status: str
    lines_added: int | None
    lines_removed: int | None
    untracked_lines: int | None = None


def _write_agent(root: Path) -> Path:
    """An agent whose sessions work in their workspace, as the Changes panel needs."""
    agent_dir = root / "changes-listing-agent"
    agent_dir.mkdir()
    (agent_dir / "changes-listing-agent.yaml").write_text(
        "name: changes-listing-agent\n"
        "executor:\n"
        "  harness: openai-agents\n"
        "  model: gpt-5.4\n"
        "prompt: Answer the user.\n"
        "os_env:\n"
        "  type: caller_process\n"
        "  cwd: .\n"
        "  sandbox:\n"
        "    type: none\n"
    )
    return agent_dir


def _git(repo: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-C", str(repo), "-c", "user.email=e2e@example.com", "-c", "user.name=e2e", *args],
        check=True,
        capture_output=True,
    )


def _lines(prefix: str, count: int) -> str:
    return "".join(f"{prefix} line {index}\n" for index in range(count))


def _write(repo: Path, path: str, text: str) -> None:
    target = repo / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text)


def _build_repository(repo: Path) -> list[_Change]:
    """Commit a tree, then leave about 9,500 changes in it; return them."""
    modified = [f"{_NESTED}/src/pkg_{i // 200:02d}/module_{i:05d}.py" for i in range(7_600)]
    modified += [f"{_NESTED}/docs/café notes {i:02d}.md" for i in range(50)]
    modified += [f"web/src/view_{i:04d}.ts" for i in range(550)]
    deleted = [f"{_NESTED}/src/old/legacy_{i:04d}.py" for i in range(300)]
    renamed = [
        (f"{_NESTED}/src/moved/from_{i:03d}.py", f"{_NESTED}/src/renamed/to_{i:03d}.py")
        for i in range(100)
    ]
    renamed += [
        (f"{_NESTED}/docs/old name {i}.md", f"{_NESTED}/docs/nouveau nom é {i}.md")
        for i in range(10)
    ]
    untracked = [f"{_NESTED}/generated/batch_{i // 100:02d}/out_{i:04d}.txt" for i in range(900)]
    untracked += [f"web/new/page_{i:02d}.ts" for i in range(50)]

    repo.mkdir()
    _git(repo, "init", "-q")
    for index, path in enumerate(modified):
        _write(repo, path, _lines(f"original {index}", 3 + index % 7))
    for index, path in enumerate(deleted):
        _write(repo, path, _lines(f"legacy {index}", 2 + index % 5))
    for index, (source, _) in enumerate(renamed):
        _write(repo, source, _lines(f"moved {index}", 4))
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "start")

    changes = []
    for index, path in enumerate(modified):
        kept = _lines(f"original {index}", 3 + index % 7).splitlines(keepends=True)
        dropped, added = index % 3, 1 + index % 4
        _write(repo, path, "".join(kept[dropped:]) + _lines(f"edit {index}", added))
        changes.append(_Change(path, "modified", added, dropped))
    for index, path in enumerate(deleted):
        (repo / path).unlink()
        changes.append(_Change(path, "deleted", 0, 2 + index % 5))
    for source, destination in renamed:
        (repo / destination).parent.mkdir(parents=True, exist_ok=True)
        _git(repo, "mv", source, destination)
        # Line counts come from a diff without rename detection: the whole file is added.
        changes.append(_Change(destination, "modified", 4, 0))
    for index, path in enumerate(untracked):
        _write(repo, path, _lines(f"new {index}", 1 + index % 5))
        changes.append(_Change(path, "created", None, None, 1 + index % 5))
    # Editor temp files are never listed.
    _write(repo, f"{_NESTED}/src/pkg_00/module_00000.py.tmp", "scratch\n")
    _write(repo, f"{_NESTED}/notes.txt~", "backup\n")
    return changes


def _expected(repo: Path, changes: list[_Change], workspace: str) -> list[dict[str, Any]]:
    """The listing a session in *workspace* (relative to *repo*) must return, in order."""
    prefix = f"{workspace}/" if workspace else ""
    entries = []
    for change in changes:
        if not change.path.startswith(prefix):
            continue
        size = mtime = None
        if change.status != "deleted":
            stat = (repo / change.path).stat()
            size, mtime = stat.st_size, int(stat.st_mtime)
        entries.append(
            {
                "path": change.path[len(prefix) :],
                "status": change.status,
                "bytes": size,
                "modified_at": mtime,
                "lines_added": change.lines_added,
                "lines_removed": change.lines_removed,
                "untracked_lines": change.untracked_lines,
            }
        )
    entries.sort(key=lambda entry: (entry["modified_at"] or 0, entry["path"]), reverse=True)
    return entries


def _listed(response: httpx.Response) -> list[dict[str, Any]]:
    assert response.status_code == 200, response.text[:500]
    keys = ("path", "status", "bytes", "modified_at", "lines_added", "lines_removed")
    return [
        {**{key: entry[key] for key in keys}, "untracked_lines": entry.get("untracked_lines")}
        for entry in response.json()["data"]
    ]


def _start_session(
    client: httpx.Client, host: Host, agent_id: str, workspace: Path
) -> tuple[str, int]:
    """Start a session on *host* in *workspace*; return its id and its runner's pid."""
    created = client.post(
        "/v1/sessions",
        json={"agent_id": agent_id, "host_id": host.host_id, "workspace": str(workspace)},
        timeout=120.0,
    )
    created.raise_for_status()
    session_id = created.json()["id"]
    runner_id = _session(client, session_id)["runner_id"]
    poll_until(lambda: _runner_online(client, runner_id), timeout_s=120)
    launched = re.compile(
        rf"Launched runner {re.escape(runner_id)} for workspace .* \(pid=(\d+)\)"
    )
    match = launched.search(host.log_path.read_text(errors="replace"))
    assert match, f"host never logged launching runner {runner_id}"
    return session_id, int(match.group(1))


def _process_cpu_s(pid: int) -> float:
    """CPU seconds of all *pid*'s threads, without the children it ran (e.g. ``git``)."""
    stat = Path(f"/proc/{pid}/stat").read_text()
    fields = stat[stat.rindex(")") + 2 :].split()
    return (int(fields[11]) + int(fields[12])) / os.sysconf("SC_CLK_TCK")


def _runner_cpu_s(client: httpx.Client, url: str, runner_pid: int) -> float:
    """The fewest CPU seconds the runner spent on one of a few identical listings."""
    spent = []
    for _ in range(_MEASURED_LISTINGS):
        before = _process_cpu_s(runner_pid)
        response = client.get(url)
        spent.append(_process_cpu_s(runner_pid) - before)
        assert response.status_code == 200, response.text[:500]
    return min(spent)


def _least_work_cpu_s(workspace: Path, listing: list[dict[str, Any]]) -> float:
    """This thread's fewest CPU seconds to stat, build and encode *listing* again."""
    best = float("inf")
    for _ in range(_MEASURED_LISTINGS):
        started = time.thread_time()
        records = []
        for entry in listing:
            try:
                stat = os.stat(os.path.join(workspace, entry["path"]))
                size, mtime = stat.st_size, int(stat.st_mtime)
            except OSError:
                size = mtime = None
            records.append({**entry, "bytes": size, "modified_at": mtime})
        json.dumps({"object": "list", "data": records, "has_more": False})
        best = min(best, time.thread_time() - started)
    return best


@pytest.mark.min_runner_version("0.27.0")
def test_large_changes_listing_is_exact_and_cheap_for_the_runner(
    tmp_path: Path,
    live_server: str,
    http_client: httpx.Client,
    mock_llm_server_url: str,
) -> None:
    repo = tmp_path / "repo"
    changes = _build_repository(repo)
    with isolated_host(
        tmp_path / "host",
        live_server,
        env={"OPENAI_BASE_URL": f"{mock_llm_server_url}/v1", "OPENAI_API_KEY": "mock-key"},
        ready=lambda host: host.wait_online(http_client, timeout=90),
    ) as host:
        agent_id = lookup_agent_id(http_client, upload_agent(http_client, _write_agent(tmp_path)))
        ratios = {}
        for workspace in ("", _NESTED):
            directory = repo / workspace if workspace else repo
            session_id, runner_pid = _start_session(http_client, host, agent_id, directory)
            url = f"/v1/sessions/{session_id}/resources/environments/default/changes"

            listing = _listed(http_client.get(url, timeout=120.0))
            expected = _expected(repo, changes, workspace)
            assert len(listing) == len(expected), (workspace, len(listing), len(expected))
            assert listing == expected, workspace

            runner_cpu = _runner_cpu_s(http_client, url, runner_pid)
            least_work = _least_work_cpu_s(directory, listing)
            ratios[workspace or "."] = (runner_cpu, least_work, runner_cpu / least_work)
        print(f"runner CPU per listing vs least work: {ratios}")
        for workspace, (runner_cpu, least_work, ratio) in ratios.items():
            assert ratio <= _MAX_CPU_RATIO, (
                f"a {len(changes)}-change listing in {workspace!r} cost the runner "
                f"{runner_cpu:.3f}s of CPU, {ratio:.1f}x the {least_work:.3f}s to stat, "
                f"build and encode it"
            )
