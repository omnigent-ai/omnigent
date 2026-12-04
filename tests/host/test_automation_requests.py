"""The host makes only scheduled-task calls, signed for the URL's own workspace."""

from __future__ import annotations

import json

import httpx

from omnigent.host.automation_requests import run_automation_request
from omnigent.host.frames import (
    HostAutomationRequestFrame,
    HostAutomationResultFrame,
    decode_host_frame,
    encode_host_frame,
)

API = "https://automation.example.com/api/2.0/agent/scheduled-tasks"


class _Bearer(httpx.Auth):
    def auth_flow(self, request):
        request.headers["Authorization"] = "Bearer owner-token"
        yield request


def _resolver(resolved_host: str = "https://automation.example.com"):
    calls: list[str] = []

    def resolve(host: str):
        calls.append(host)
        return _Bearer(), resolved_host

    return resolve, calls


def _frame(url: str = API, method: str = "POST", body=None) -> HostAutomationRequestFrame:
    return HostAutomationRequestFrame(request_id="r1", method=method, url=url, body=body)


def test_frames_round_trip() -> None:
    request = _frame(body={"scheduled_task": {"display_name": "x"}})
    assert decode_host_frame(encode_host_frame(request)) == request
    result = HostAutomationResultFrame(request_id="r1", status_code=201, body="{}")
    assert decode_host_frame(encode_host_frame(result)) == result


def test_refuses_anything_but_scheduled_task_calls_without_resolving_a_login() -> None:
    resolve, calls = _resolver()
    for frame in (
        _frame(url="http://automation.example.com/api/2.0/agent/scheduled-tasks"),
        _frame(url="https://automation.example.com/api/2.0/clusters/list"),
        _frame(url="https://user:pw@automation.example.com/api/2.0/agent/scheduled-tasks"),
        _frame(method="PUT"),
        _frame(url=API + "?page_size=50"),
        _frame(url=API + "/t1/permissions/bo@example.com", method="PUT"),
        _frame(url=API + "/t1/runs/r1/permissions", method="PUT"),
        # Dot segments are resolved before sending, which would reach other APIs.
        _frame(url=API + "/../permissions", method="PUT"),
        _frame(url=API + "/t1/permissions/..", method="DELETE"),
        _frame(url=API + "/t1/permissions/%2E%2E", method="DELETE"),
        _frame(url=API + "/t1/permissions/..%2F..%2F..%2Fclusters%2Fdelete", method="DELETE"),
        _frame(url=API + "/t1/permissions/a%5Cb", method="DELETE"),
        _frame(
            url="https://automation.example.com/api/2.0/clusters/delete/a/scheduled-tasks/../.."
        ),
    ):
        result = run_automation_request(frame, resolve_auth=resolve)
        assert result.status_code == 0 and result.error, frame
    assert calls == []


def test_sharing_one_task_with_a_person_is_allowed() -> None:
    resolve, calls = _resolver()
    sent: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append((request.method, request.url.path))
        return httpx.Response(200, json={})

    for frame in (
        _frame(url=API + "/t1/permissions", method="PUT", body={"user_id": "bo@example.com"}),
        _frame(url=API + "/t1/permissions/cy%2Bops@example.com", method="DELETE"),
    ):
        result = run_automation_request(
            frame, resolve_auth=resolve, transport=httpx.MockTransport(handler)
        )
        assert result.status_code == 200 and not result.error, (frame, result.error)
    assert [method for method, _ in sent] == ["PUT", "DELETE"]
    assert len(calls) == 2


def test_token_only_goes_to_its_own_workspace() -> None:
    resolve, _ = _resolver(resolved_host="https://other.example.com")
    result = run_automation_request(_frame(), resolve_auth=resolve)
    assert result.status_code == 0 and "other.example.com" in (result.error or "")


def test_signed_call_is_made_and_answered() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"schedule_id": "s-1", "username": "ann_lee"})

    resolve, calls = _resolver()
    result = run_automation_request(
        _frame(body={"scheduled_task": {}}),
        resolve_auth=resolve,
        transport=httpx.MockTransport(handler),
    )
    assert calls == ["https://automation.example.com"]
    assert result.status_code == 200 and "s-1" in result.body and result.error is None
    assert seen[0].headers["Authorization"] == "Bearer owner-token"


def test_missing_login_says_how_to_sign_in() -> None:
    def resolve(host: str):
        raise RuntimeError("no profile")

    result = run_automation_request(_frame(), resolve_auth=resolve)
    assert result.status_code == 0
    assert "databricks auth login --host https://automation.example.com" in (result.error or "")


def test_a_hung_login_lookup_is_reported_in_time(monkeypatch) -> None:
    import threading

    from omnigent.host import automation_requests

    monkeypatch.setattr(automation_requests, "LOGIN_TIMEOUT_S", 0.2)
    release = threading.Event()

    def resolve(host: str):
        release.wait(5)
        raise RuntimeError("never signed in")

    result = run_automation_request(_frame(), resolve_auth=resolve)
    release.set()
    assert result.status_code == 0
    assert "timed out" in (result.error or "") and "databricks auth login" in (result.error or "")


def test_a_large_answer_is_passed_on_whole_and_a_too_large_one_refused(monkeypatch) -> None:
    from omnigent.host import automation_requests

    resolve, _ = _resolver()
    # Several Slack watchers' instructions make an owner's listing far bigger than 64 KB.
    listing = {
        "scheduled_tasks": [{"id": f"t{index}", "prompt": "x" * 30_000} for index in range(4)]
    }

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=listing)

    def call():
        return run_automation_request(
            _frame(method="GET"), resolve_auth=resolve, transport=httpx.MockTransport(handler)
        )

    whole = call()
    assert whole.status_code == 200 and not whole.error
    assert json.loads(whole.body) == listing
    monkeypatch.setattr(automation_requests, "_BODY_MAX_CHARS", 1000)
    refused = call()
    assert refused.status_code == 0 and "too large" in refused.error
