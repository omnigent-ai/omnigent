"""A real host classifies large ignored subtrees over the server's workspace tunnel."""

from __future__ import annotations

import json
import statistics
import sys
import time
from pathlib import Path

import httpx
import pytest
import yaml

from omnigent.api.workspace.v1alpha1.workspace_connect import WorkspaceServiceClientSync
from omnigent.api.workspace.v1alpha1.workspace_pb2 import ListDirectoryRequest
from omnigent.runner.identity import OMNIGENT_INTERNAL_WS_ORIGIN
from tests._helpers.server_runner import server_runner
from tests._helpers.session import bundle_files, post_session_bundle
from tests.host.test_workspace_git_runner import _git, _repository


@pytest.mark.skipif(sys.platform == "win32", reason="the host signals POSIX process groups")
def test_ignored_subtrees_with_many_tracked_files_remain_visible_over_the_host_tunnel(
    tmp_path: Path,
) -> None:
    with server_runner(
        tmp_path / "stack", server_env={"OMNIGENT_FEATURES": "workspace_api_server_access"}
    ) as stack:
        root = _repository(stack.workspace)
        (root / ".gitignore").write_text("vendor/\nempty/\n*.log\n")
        directory = root / "browse"
        (directory / "empty").mkdir(parents=True)
        (directory / "tracked.log").write_text("kept\n")
        (directory / "visible.txt").write_text("visible\n")
        count = 4_000
        for index in range(count):
            path = (
                directory / "vendor" / f"package-{index // 100:03}" / "src" / f"file-{index:05}.py"
            )
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("x\n")
        _git(directory, "add", "-f", "vendor", "tracked.log")
        listing = _git(directory, "ls-files", "-z", "--cached", "--", "vendor", "tracked.log")
        assert len(listing.encode()) > 64 * 1024
        stack.start_host()
        config = {
            "spec_version": 1,
            "name": "gitignore-tracked-output",
            "prompt": "Answer the user.",
            "executor": {
                "type": "omnigent",
                "model": "unused",
                "config": {"harness": "openai-agents"},
                "auth": {
                    "type": "api_key",
                    "api_key": "unused",
                    "base_url": "http://127.0.0.1:9/v1",
                },
            },
            "os_env": {"type": "caller_process", "sandbox": {"type": "none"}},
        }
        with httpx.Client(base_url=stack.base_url, trust_env=False, timeout=60) as client:
            created = post_session_bundle(
                client.post,
                "/v1/sessions",
                bundle_files({"config.yaml": yaml.safe_dump(config).encode()}),
                metadata={"host_id": stack.host_id, "workspace": str(root)},
                headers={"Origin": OMNIGENT_INTERNAL_WS_ORIGIN},
            )
            created.raise_for_status()
            session_id = created.json()["session_id"]

        samples = []
        with WorkspaceServiceClientSync(
            f"{stack.base_url}/v1/sessions/{session_id}/workspace", timeout_ms=30_000
        ) as workspace:
            for _ in range(5):
                started = time.perf_counter()
                page = workspace.list_directory(ListDirectoryRequest(path="browse"))
                samples.append(time.perf_counter() - started)
                states = {entry.name: entry.ignored for entry in page.entries}
                assert states == {
                    "empty": True,
                    "tracked.log": False,
                    "vendor": False,
                    "visible.txt": False,
                }
                assert page.next_page_token == ""
            token = ""
            visible = []
            for _ in range(len(states) + 1):
                page = workspace.list_directory(
                    ListDirectoryRequest(
                        path="browse", page_size=1, page_token=token, hide_ignored=True
                    )
                )
                visible.extend(entry.name for entry in page.entries)
                assert all(not entry.ignored for entry in page.entries)
                if not page.next_page_token:
                    break
                assert page.next_page_token != token
                token = page.next_page_token
            else:
                pytest.fail("Directory pagination did not finish")
            assert visible == ["tracked.log", "vendor", "visible.txt"]
        print(
            json.dumps(
                {
                    "tracked_descendants": count,
                    "git_listing_bytes": len(listing.encode()),
                    "request_wall_s": samples,
                    "median_request_wall_s": statistics.median(samples),
                }
            )
        )
