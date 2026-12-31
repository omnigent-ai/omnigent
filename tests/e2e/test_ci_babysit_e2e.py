"""A linked PR's failing CI wakes an idle session with no browser attached."""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from tests._helpers.polling import poll_until
from tests._helpers.server_runner import server_runner
from tests.e2e.conftest import configure_mock_llm, get_mock_requests
from tests.e2e_ui.github._gh_shim import create_session, make_checkout, stack_env, write_gh_shim


@pytest.mark.posix_only
@pytest.mark.timeout(150)
def test_ci_babysit_wakes_the_linked_session(
    tmp_path: Path, isolated_mock_llm_server_url: str
) -> None:
    model = isolated_mock_llm_server_url
    url = "https://github.com/example/app/pull/42"
    head = "a" * 40
    binary = tmp_path / "bin"
    # Only the external forge and model are scripted. The runner reads the PR through gh.
    write_gh_shim(
        binary,
        repo="example/app",
        pr={
            "number": 42,
            "title": "Enable search",
            "url": url,
            "author": {"login": "contributor"},
            "state": "OPEN",
            "isDraft": False,
            "headRefOid": head,
            "headRefName": "search",
            "baseRefName": "main",
            "statusCheckRollup": [
                {"name": "untrusted-job-name", "status": "COMPLETED", "conclusion": "FAILURE"}
            ],
        },
    )
    workspace = tmp_path / "checkout"
    make_checkout(workspace, branch="search", remote="https://github.com/example/app.git")
    runtime = tmp_path / "runtime"
    runtime.mkdir()
    env = stack_env(binary, runtime, model)
    server_env = {"OMNIGENT_FEATURES": "session_timers,ci_babysit"}
    configure_mock_llm(model, [{"text": "I inspected the failing job."}], match=head)
    with server_runner(runtime, base_env=env, server_env=server_env, workspace=workspace) as stack:
        stack.start_runner()
        session = create_session(stack.base_url, stack.runner_id, workspace)
        with httpx.Client(
            base_url=f"{stack.base_url}/v1/sessions/{session}/", timeout=30
        ) as client:
            path = "pull-requests/ci-babysit"
            watch = {"url": url, "enabled": True}
            assert client.put(path, json=watch).status_code == 400
            linked = client.post("resources/github/prs", json={"url": url, "action": "attach"})
            assert linked.status_code == 200, linked.text
            for _ in range(2):
                armed = client.put(path, json=watch)
                assert armed.status_code == 200, armed.text
                assert armed.json()["state"] == "watching"

            def received() -> bool:
                status = client.get(path, params={"url": url}).json()
                return status["wakes"] == 1 and any(
                    head in json.dumps(req) for req in get_mock_requests(model)
                )

            poll_until(received, timeout_s=60)
            [request] = [req for req in get_mock_requests(model) if head in json.dumps(req)]
            assert url in json.dumps(request)
            assert "untrusted-job-name" not in json.dumps(request)
            assert client.get(path, params={"url": url}).json() == {
                "state": "watching",
                "wakes": 1,
                "last_head": head,
            }
            stopped = client.put(path, json={"url": url, "enabled": False})
            assert stopped.json()["state"] == "off"
            assert client.get(path, params={"url": url}).json() == stopped.json()
