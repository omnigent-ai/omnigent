"""Real editor saves, Changes reads and diffs through the server/runner tunnel."""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest
import yaml

from omnigent.runner.identity import OMNIGENT_INTERNAL_WS_ORIGIN
from tests._helpers.server_runner import server_runner
from tests._helpers.session import bind_session_runner, bundle_files, post_session_bundle

_REPO = Path(__file__).resolve().parents[2]
_ROUNDS = 32
# Profile only the real registry listing; neither events nor results are injected.
_PROFILE_RUNNER = """
import cProfile
import json
import os

from omnigent.runtime.filesystem_registry import AgentEditFilesystemRegistry

_list = AgentEditFilesystemRegistry._list_observed_files


def _measured_list(self, conversation_id, **kwargs):
    profile = cProfile.Profile()
    result = profile.runcall(_list, self, conversation_id, **kwargs)
    checks = sum(
        entry.callcount
        for entry in profile.getstats()
        if getattr(entry.code, "co_name", None) == "_is_ephemeral"
        and entry.code.co_filename.endswith("/runtime/filesystem_registry.py")
    )
    with open(os.environ["E2E_OBSERVED_CHANGES_PROFILE"], "a") as output:
        output.write(json.dumps({
            "session_id": conversation_id,
            "path_checks": checks,
            "returned": len(result),
        }) + "\\n")
    return result


AgentEditFilesystemRegistry._list_observed_files = _measured_list

from omnigent.runner._entry import main

main()
"""


def _create_session(client: httpx.Client, runner_id: str, name: str) -> str:
    config = {
        "spec_version": 1,
        "name": name,
        "prompt": "Answer the user.",
        "executor": {
            "type": "omnigent",
            "model": name,
            "config": {"harness": "openai-agents"},
            "auth": {"type": "api_key", "api_key": "unused", "base_url": "http://127.0.0.1:9/v1"},
        },
        "os_env": {"type": "caller_process", "sandbox": {"type": "none"}},
    }
    created = post_session_bundle(
        client.post,
        "/v1/sessions",
        bundle_files({"config.yaml": yaml.safe_dump(config).encode()}),
        headers={"Origin": OMNIGENT_INTERNAL_WS_ORIGIN},
    )
    created.raise_for_status()
    session_id = created.json()["session_id"]
    bind_session_runner(client.patch, "", session_id, runner_id)
    return session_id


@pytest.mark.min_runner_version("0.26.0")
def test_repeated_editor_saves_list_paths_not_edit_history(tmp_path: Path) -> None:
    profile_path = tmp_path / "observed-changes-profile.jsonl"
    paths = ["first.txt", "second.txt", "third.txt", "fourth.txt"]
    with (
        server_runner(tmp_path / "stack", server_cwd=_REPO) as stack,
        httpx.Client(base_url=stack.base_url, trust_env=False, timeout=30.0) as client,
    ):
        for path in paths:
            (stack.workspace / path).write_text("original\n")
        stack.start_runner(
            cwd=_REPO,
            bootstrap=_PROFILE_RUNNER,
            env={"E2E_OBSERVED_CHANGES_PROFILE": str(profile_path)},
        )
        session_id = _create_session(client, stack.runner_id, "observed-changes-compaction")
        other_id = _create_session(client, stack.runner_id, "observed-changes-isolation")
        resources = f"/v1/sessions/{session_id}/resources/environments/default"
        other_resources = f"/v1/sessions/{other_id}/resources/environments/default"
        statuses = dict.fromkeys(paths, "modified")

        def save(path: str, content: str) -> None:
            response = client.put(
                f"{resources}/filesystem/{path}",
                json={"content": content, "encoding": "utf-8"},
            )
            assert response.status_code == 200, response.text
            assert (stack.workspace / path).read_text() == content

        def changed() -> dict[str, str]:
            response = client.get(f"{resources}/changes")
            assert response.status_code == 200, response.text
            return {entry["path"]: entry["status"] for entry in response.json()["data"]}

        for round_number in range(_ROUNDS):
            for path in paths:
                save(path, f"revision {round_number}\n")
            if round_number in (0, _ROUNDS - 1):
                assert changed() == statuses
        other_changes = client.get(f"{other_resources}/changes")
        assert other_changes.status_code == 200, other_changes.text
        assert other_changes.json()["data"] == []

        for path in (paths[0], paths[2]):
            response = client.get(f"{resources}/diff/{path}")
            assert response.status_code == 200, response.text
            diff = response.json()
            assert diff["before"] == "original\n"
            assert diff["after"] == f"revision {_ROUNDS - 1}\n"

        for path in (paths[0], paths[2]):
            deleted = client.delete(f"{resources}/filesystem/{path}")
            assert deleted.status_code == 200, deleted.text
        assert changed() == {
            paths[0]: "deleted",
            paths[1]: "modified",
            paths[2]: "deleted",
            paths[3]: "modified",
        }
        for path in (paths[0], paths[2]):
            save(path, "recreated\n")
        assert changed() == statuses
        save(paths[0], "original\n")
        assert changed() == {path: status for path, status in statuses.items() if path != paths[0]}
        save(paths[0], "changed again\n")
        assert changed() == statuses

        rows = [json.loads(line) for line in profile_path.read_text().splitlines()]
        print(json.dumps({"editor_saves": _ROUNDS * len(paths) + 4, "listings": rows}))
        own_listings = [row for row in rows if row["session_id"] == session_id]
        assert len(own_listings) == 6, rows
        assert [row["path_checks"] for row in own_listings] == [4, 4, 4, 4, 3, 4], rows
