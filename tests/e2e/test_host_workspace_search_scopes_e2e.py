"""A real host searches the Git index with many overlapping and disjoint scopes."""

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
from omnigent.api.workspace.v1alpha1.workspace_pb2 import (
    FILE_SEARCH_MODE_FUZZY,
    FILE_SEARCH_MODE_SUBSTRING,
    FILE_SEARCH_SOURCE_GIT_INDEX,
    SearchFilesRequest,
)
from omnigent.runner.identity import OMNIGENT_INTERNAL_WS_ORIGIN
from tests._helpers.server_runner import server_runner
from tests._helpers.session import bundle_files, post_session_bundle
from tests.host.test_workspace_git_runner import _git, _repository


@pytest.mark.skipif(sys.platform == "win32", reason="the host signals POSIX process groups")
def test_search_scopes_over_the_host_tunnel(tmp_path: Path) -> None:
    checkout = Path(__file__).resolve().parents[2]
    with server_runner(
        tmp_path / "stack",
        server_cwd=checkout,
        server_env={"OMNIGENT_FEATURES": "workspace_api_server_access"},
    ) as stack:
        root = _repository(stack.workspace)
        for directory in ("src", "src/vendor", "src/vendor-extra", "outside"):
            (root / directory).mkdir(parents=True, exist_ok=True)
            (root / directory / "hit.txt").write_text("hit\n")
        _git(root, "add", ".")
        stack.start_host(cwd=checkout)
        config = {
            "spec_version": 1,
            "name": "workspace-search-scopes",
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

        request = SearchFilesRequest(
            query="hit",
            mode=FILE_SEARCH_MODE_SUBSTRING,
            source=FILE_SEARCH_SOURCE_GIT_INDEX,
            include_directories=["src/vendor", "src", "src"],
            exclude_directories=[
                *(f"unused-{index:04d}" for index in range(8_000)),
                "src/vendor/deep",
                "src/vendor",
                "src/vendor",
            ],
        )
        samples = []
        with WorkspaceServiceClientSync(
            f"{stack.base_url}/v1/sessions/{session_id}/workspace", timeout_ms=30_000
        ) as workspace:
            for _ in range(5):
                started = time.perf_counter()
                response = workspace.search_files(request)
                samples.append(time.perf_counter() - started)
                assert [result.entry.path for result in response.results] == [
                    "src/hit.txt",
                    "src/vendor-extra/hit.txt",
                ]
                assert response.source == FILE_SEARCH_SOURCE_GIT_INDEX
                assert not response.truncated
                assert not response.index_incomplete

            request.mode = FILE_SEARCH_MODE_FUZZY
            request.query = "ht"
            request.maximum_results = 1
            ranked = workspace.search_files(request)
            assert ranked.truncated
            (best,) = ranked.results
            assert best.entry.path == "src/hit.txt"
            assert best.score > 0
            assert "".join(best.entry.path[i] for i in best.matched_indices) == request.query
        print(
            json.dumps(
                {
                    "disjoint_exclusions": 8_000,
                    "request_wall_s": samples,
                    "median_request_wall_s": statistics.median(samples),
                }
            )
        )
