"""A real host streams only the requested patch when Git also emits its descendants."""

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
from omnigent.api.workspace.v1alpha1.workspace_pb2 import ReadComparisonPatchRequest
from omnigent.runner.identity import OMNIGENT_INTERNAL_WS_ORIGIN
from tests._helpers.server_runner import server_runner
from tests._helpers.session import bundle_files, post_session_bundle
from tests.host.test_workspace_comparison_patch import _commit_all, _reference_patch
from tests.host.test_workspace_git_runner import _repository


@pytest.mark.skipif(sys.platform == "win32", reason="the host signals POSIX process groups")
def test_a_replaced_file_patch_excludes_many_descendants_over_the_host_tunnel(
    tmp_path: Path,
) -> None:
    with server_runner(
        tmp_path / "stack", server_env={"OMNIGENT_FEATURES": "workspace_api_server_access"}
    ) as stack:
        root = _repository(stack.workspace)
        (root / "replaced").write_text("old\n")
        base = _commit_all(root, "base")
        (root / "replaced").unlink()
        (root / "replaced").mkdir()
        for index in range(1_000):
            (root / "replaced" / f"file-{index:04d}.txt").write_text("new\n")
        head = _commit_all(root, "head")
        reference = _reference_patch(root, base, head)
        assert reference.count(b"diff --git ") == 1_001
        expected = b"diff --git " + reference.split(b"diff --git ", 2)[1]
        stack.start_host()
        config = {
            "spec_version": 1,
            "name": "comparison-patch",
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
                messages = list(
                    workspace.read_comparison_patch(
                        ReadComparisonPatchRequest(base=base, head=head, paths=["replaced"])
                    )
                )
                samples.append(time.perf_counter() - started)
                assert len(messages) == 2
                assert messages[0].HasField("file") and messages[0].file.path == "replaced"
                assert messages[0].file.patch == expected
                assert not messages[0].file.too_large
                assert messages[1].HasField("page")
                assert messages[1].page.next_start_after == ""
        print(
            json.dumps(
                {
                    "descendants": 1_000,
                    "git_patch_bytes": len(reference),
                    "returned_patch_bytes": len(expected),
                    "request_wall_s": samples,
                    "median_request_wall_s": statistics.median(samples),
                }
            )
        )
