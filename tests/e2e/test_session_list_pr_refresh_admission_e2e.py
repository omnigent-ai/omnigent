"""A real session-list request admits PR refreshes without copying a full window."""

from __future__ import annotations

import json
import shutil
import sys
from pathlib import Path

import httpx
import pytest
import yaml

from tests._helpers.polling import poll_until
from tests._helpers.server_runner import server_runner
from tests._helpers.session import bundle_files, post_session_bundle

_REPO = Path(__file__).resolve().parents[2]
_REFRESH_STATS_BOOTSTRAP = """
import json
import os
import time

from omnigent.server import session_pull_requests

_init = session_pull_requests.PullRequestRefresher.__init__
_request = session_pull_requests.PullRequestRefresher.request


def _seeded_init(self, *args, **kwargs):
    _init(self, *args, **kwargs)
    now = time.monotonic()
    self._attempted.update(
        ((0, f"previous-{index}"), now)
        for index in range(session_pull_requests._ATTEMPTS_MAX)
    )


def _recorded_request(self, session_id):
    before = self._attempted
    count = len(before)
    started = time.thread_time()
    _request(self, session_id)
    row = {
        "session_id": session_id,
        "attempts_before": count,
        "attempts_after": len(self._attempted),
        "copied": self._attempted is not before,
        "cpu_ms": (time.thread_time() - started) * 1000,
    }
    with open(os.environ["E2E_REFRESH_STATS_FILE"], "a") as out:
        out.write(json.dumps(row) + "\\n")


session_pull_requests.PullRequestRefresher.__init__ = _seeded_init
session_pull_requests.PullRequestRefresher.request = _recorded_request

from omnigent.cli import main

main()
"""


@pytest.mark.posix_only
@pytest.mark.timeout(180)
def test_session_list_refreshes_prs_with_a_full_fresh_admission_window(tmp_path: Path) -> None:
    stats_file = tmp_path / "refresh-admissions.jsonl"
    binary = tmp_path / "bin"
    binary.mkdir()
    # The workspace has no repository; never let an ambient forge CLI use credentials.
    gh = binary / "gh"
    gh.write_text(f"#!{sys.executable}\nraise SystemExit(1)\n")
    gh.chmod(0o755)
    git = shutil.which("git")
    assert git is not None, "the host's workspace reader requires git"
    (binary / "git").symlink_to(git)
    config = {
        "spec_version": 1,
        "name": "session-list-pr-refresh",
        "prompt": "Answer the user.",
        "executor": {
            "type": "omnigent",
            "model": "unused",
            "config": {"harness": "openai-agents"},
            "auth": {"type": "api_key", "api_key": "unused", "base_url": "http://127.0.0.1:9/v1"},
        },
    }
    bundle = bundle_files({"config.yaml": yaml.safe_dump(config).encode()})
    with (
        server_runner(
            tmp_path / "stack",
            server_bootstrap=_REFRESH_STATS_BOOTSTRAP,
            server_env={"E2E_REFRESH_STATS_FILE": str(stats_file)},
            base_env={"PATH": str(binary)},
            server_cwd=_REPO,
        ) as stack,
        httpx.Client(base_url=stack.base_url, trust_env=False, timeout=30) as client,
    ):
        stack.start_host(cwd=_REPO)
        session_ids = []
        for index in range(3):
            created = post_session_bundle(
                client.post,
                "/v1/sessions",
                bundle,
                metadata={
                    "title": f"PR refresh {index}",
                    "host_id": stack.host_id,
                    "workspace": str(stack.workspace),
                },
            )
            created.raise_for_status()
            session_ids.append(created.json()["session_id"])
        listed = client.get("/v1/sessions", params={"visibility": "all", "limit": 30})
        listed.raise_for_status()
        assert {row["id"] for row in listed.json()["data"]} == set(session_ids)

        def all_refreshed() -> bool:
            responses = [
                client.get(f"/v1/sessions/{session_id}/pull-requests")
                for session_id in session_ids
            ]
            for response in responses:
                response.raise_for_status()
            return all(response.json()["synced"] for response in responses)

        poll_until(all_refreshed, timeout_s=30, interval_s=0.1)
        rows = [json.loads(line) for line in stats_file.read_text().splitlines()]

    print(json.dumps({"sessions": len(session_ids), "admissions": rows}))
    assert {row["session_id"] for row in rows} == set(session_ids)
    assert len(rows) == len(session_ids)
    assert all(row["attempts_before"] >= 10_000 for row in rows), rows
    assert all(row["attempts_after"] == row["attempts_before"] + 1 for row in rows), rows
    assert not any(row["copied"] for row in rows), rows
