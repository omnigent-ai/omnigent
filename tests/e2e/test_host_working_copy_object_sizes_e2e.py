"""Shared blobs are sized once per batch through the real server and host tunnel."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import httpx
import pytest
import yaml

from omnigent.api.workspace.v1alpha1.workspace_connect import WorkspaceServiceClientSync
from omnigent.api.workspace.v1alpha1.workspace_pb2 import (
    CHANGE_STATUS_ADDED,
    CHANGE_STATUS_DELETED,
    CHANGE_STATUS_MODIFIED,
    COMPARISON_KIND_REVISIONS,
    Comparison,
    ListWorkingCopyChangesRequest,
    ReadBaseFileRequest,
)
from omnigent.runner.identity import OMNIGENT_INTERNAL_WS_ORIGIN
from tests._helpers.host import isolated_host
from tests._helpers.live_server import isolated_local_server
from tests._helpers.session import bundle_files, post_session_bundle
from tests.host.test_workspace_git_runner import _repository
from tests.host.test_workspace_git_working_copy import _commit, _head

_HOST_BOOTSTRAP = """
import json
import os
from pathlib import Path

from omnigent.host.workspace_git import working_copy
from omnigent.host.workspace_git.runner import GitRepository

real_run = GitRepository.run_unchecked

async def recorded(self, arguments, **options):
    output = await real_run(self, arguments, **options)
    if list(arguments[:2]) == ["cat-file", "--batch-check"]:
        with open(os.environ["OBJECT_SIZE_PROBES"], "a") as trace:
            trace.write(json.dumps({
                "objects": options["stdin"].decode().splitlines(),
                "output_bytes": len(output.stdout),
                "pid": os.getpid(),
                "source": str(Path(working_copy.__file__).resolve()),
            }) + "\\n")
    return output

GitRepository.run_unchecked = recorded
from omnigent.host._daemon_entry import main
main()
"""


@pytest.mark.skipif(sys.platform == "win32", reason="the host signals POSIX process groups")
def test_shared_blob_sizes_over_the_host_tunnel(tmp_path: Path) -> None:
    checkout = Path(__file__).resolve().parents[2]
    root = _repository(tmp_path / "workspace")
    paths = [f"generated/file-{index:04d}.txt" for index in range(1_000)]
    (root / "generated").mkdir()
    before, after = b"shared before\n", b"shared after\n"
    for path in [*paths, "empty.txt", "deleted.txt"]:
        (root / path).write_bytes(before)
    _commit(root, "base")
    base = _head(root)
    for path in [*paths, "added.txt"]:
        (root / path).write_bytes(after)
    (root / "empty.txt").write_bytes(b"")
    (root / "deleted.txt").unlink()
    _commit(root, "head")
    head = _head(root)
    trace = tmp_path / "object-size-probes.jsonl"
    # No ambient credentials, native CLIs, or production endpoints belong to this stack.
    base_env = {
        "PATH": os.pathsep.join((str(Path(sys.executable).parent), os.defpath)),
        "PYTHONPATH": str(checkout),
    }
    with (
        isolated_local_server(
            tmp_path / "server",
            cwd=checkout,
            base_env=base_env,
            env={
                "OMNIGENT_FEATURES": "workspace_api_server_access",
                "OMNIGENT_SKIP_WEB_UI": "true",
            },
        ) as base_url,
        isolated_host(
            tmp_path / "host",
            base_url,
            cwd=checkout,
            base_env=base_env,
            command=[sys.executable, "-c", _HOST_BOOTSTRAP, "--server", base_url],
            env={"OBJECT_SIZE_PROBES": str(trace)},
        ) as host,
        httpx.Client(base_url=base_url, trust_env=False, timeout=60) as client,
    ):
        host.wait_online(client, require_readiness=False)
        config = {
            "spec_version": 1,
            "name": "shared-blob-sizes",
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
        created = post_session_bundle(
            client.post,
            "/v1/sessions",
            bundle_files({"config.yaml": yaml.safe_dump(config).encode()}),
            metadata={"host_id": host.host_id, "workspace": str(root)},
            headers={"Origin": OMNIGENT_INTERNAL_WS_ORIGIN},
        )
        created.raise_for_status()
        session_id = created.json()["session_id"]
        with WorkspaceServiceClientSync(
            f"{base_url}/v1/sessions/{session_id}/workspace", timeout_ms=30_000
        ) as workspace:
            response = workspace.list_working_copy_changes(
                ListWorkingCopyChangesRequest(
                    comparison=Comparison(
                        kind=COMPARISON_KIND_REVISIONS,
                        base_revision=base,
                        head_revision=head,
                    )
                )
            )
            assert not response.base.HasField("unavailable")
            assert (response.base.base, response.base.head) == (base, head)
            assert not response.unrepresentable_names
            files = {entry.path: entry for entry in response.files}
            assert list(files) == sorted([*paths, "added.txt", "deleted.txt", "empty.txt"])
            for path in paths:
                entry = files[path]
                assert entry.status == CHANGE_STATUS_MODIFIED
                assert entry.HasField("base_size") and entry.base_size == len(before)
                assert entry.committed.HasField("size") and entry.committed.size == len(after)
                assert (entry.lines_added, entry.lines_removed) == (1, 1)
                assert not entry.HasField("working") and not entry.binary and not entry.problem
            assert files["added.txt"].status == CHANGE_STATUS_ADDED
            assert not files["added.txt"].HasField("base_size")
            assert files["added.txt"].committed.size == len(after)
            assert files["deleted.txt"].status == CHANGE_STATUS_DELETED
            assert files["deleted.txt"].base_size == len(before)
            assert not files["deleted.txt"].HasField("committed")
            assert files["empty.txt"].committed.HasField("size")
            assert files["empty.txt"].committed.size == 0
            for commit, blob, expected in (
                (base, files[paths[0]].base_object, before),
                (head, files[paths[0]].committed.object, after),
            ):
                messages = list(
                    workspace.read_base_file(
                        ReadBaseFileRequest(commit=commit, path=paths[0], object=blob)
                    )
                )
                assert messages[0].HasField("metadata")
                assert not messages[0].metadata.truncated
                assert b"".join(message.data for message in messages) == expected

        batches = [json.loads(line) for line in trace.read_text().splitlines()]
        print(
            json.dumps(
                {
                    "changed_files": len(files),
                    "size_probes": [len(batch["objects"]) for batch in batches],
                    "size_output_bytes": [batch["output_bytes"] for batch in batches],
                    "host_pid": host.proc.pid,
                }
            )
        )
        assert all(batch["pid"] == host.proc.pid for batch in batches)
        assert all(
            batch["source"] == str(checkout / "omnigent/host/workspace_git/working_copy.py")
            for batch in batches
        )
        assert [len(batch["objects"]) for batch in batches] == [1, 2, 1, 1]
        assert batches[0]["objects"] == [files[paths[0]].base_object]
        assert set(batches[1]["objects"]) == {
            files[paths[0]].committed.object,
            files["empty.txt"].committed.object,
        }
