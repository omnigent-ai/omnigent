"""Script the provider and server at the real runner wait dispatch boundary."""

import asyncio
import json
from collections import deque
from pathlib import Path
from unittest.mock import Mock

import httpx
import pytest

from omnigent.runner import app, journal_tools, waits, watch
from omnigent.runner.github_resource import _shape_reviewers
from omnigent.runner.journal_tools import invalidate_server_features
from omnigent.runner.tool_dispatch import execute_tool
from omnigent.tools.builtins.wait import validate_wait_set_args
from omnigent.util import http_retry

URL = "https://github.com/acme/app/pull/7"
SESSION = "conv_wait"
A, B = "a" * 40, "b" * 40


def pr(**fields):
    checks = fields.pop("checks", {"pending": 1, "total": 1})
    return {
        "pr": {
            "state": "OPEN",
            "head_sha": A,
            "checks": {"failing": 0, "pending": 0, "total": 1, **checks},
            **fields,
        }
    }


FAIL = pr(checks={"failing": 1, "pending": 1, "total": 2, "runs": [{"name": "third-party text"}]})
GREEN = pr(checks={"total": 5, "passing": 5})
MERGED = pr(state="MERGED")
ERROR = {"pr": None, "reason": "third-party text"}
LIMIT = {"pr": None, "rate_limited": True}


class Scenario:
    def __init__(self, patch):
        self.now = 0.0
        self.delays, self.posts, self.responses = [], [], deque()
        self.enabled = True
        self.reader = Mock()
        patch.setattr(waits, "read_pull_request", self.reader)
        patch.setattr(waits, "_monotonic", lambda: self.now)
        patch.setattr(waits, "_sleep", self.sleep)
        patch.setattr(http_retry, "_clock", lambda: self.now)
        patch.setattr(http_retry, "_sleep", self.sleep)
        self.client = httpx.AsyncClient(
            transport=httpx.MockTransport(self.request), base_url="http://server.test"
        )

    async def sleep(self, seconds):
        await asyncio.sleep(0)
        self.delays.append(seconds)
        self.now += seconds

    def request(self, req):
        if req.method == "GET" and req.url.path == "/v1/info":
            return httpx.Response(200, json={"features": {"session_waits": self.enabled}})
        assert req.method == "POST" and req.url.path == f"/v1/sessions/{SESSION}/events"
        self.posts.append(json.loads(req.content))
        code = self.responses.popleft() if self.responses else 202
        if code == "unreached":
            self.now += 601
            code = 503
        if code == 409:
            return httpx.Response(409, json={"error": {"code": "managed_launch_failed"}})
        if code == "not_run":
            return httpx.Response(202, json={"actor_without_edit": True})
        return httpx.Response(code, json={})

    async def start(self, *reads, **args):
        scripted = iter(reads)
        self.reader.side_effect = lambda *_: next(scripted, ERROR)
        return json.loads(
            await execute_tool(
                tool_name="sys_wait_set",
                arguments=json.dumps(
                    {"pull_request": URL + "/files", "interval_seconds": 60, **args}
                ),
                conversation_id=SESSION,
                server_client=self.client,
                caller_user_id="alice",
            )
        )

    async def finish(self, result):
        assert result["status"] == "waiting", result
        await asyncio.wait_for(app._session_timers[SESSION][result["watch_id"]], 2)
        assert watch.active_watch_count(SESSION) == 0
        return [p["data"]["content"][0]["text"] for p in self.posts]


@pytest.fixture
async def run(monkeypatch):
    case = Scenario(monkeypatch)
    async with case.client:
        try:
            yield case
        finally:
            for key in list(app._session_timers.get(SESSION, {})):
                app.cancel_timer(SESSION, key)


@pytest.mark.parametrize(
    "args",
    [
        {"pull_request": None},
        {"pull_request": "https://example.com/no-pr"},
        {"interval_seconds": 59},
        {"interval_seconds": True},
        {"deadline_seconds": 604801},
        {"wake_on": "approved"},
        {"wake_on": ["pending"]},
        {"repeat": "false"},
        {"note": "x" * 1025},
    ],
)
def test_invalid_arguments(args):
    error = validate_wait_set_args({"pull_request": URL, **args})
    assert isinstance(error, str) and next(iter(args)) in error


async def test_failure_message_contains_only_trusted_metadata(run):
    result = await run.start(pr(), FAIL, note="check CI")
    assert result["durable"] is False and result["pull_request"] == URL
    [message] = await run.finish(result)
    assert message.splitlines() == [
        f"[System: wait {result['watch_id']} triggered]",
        "note: 'check CI'",
        f"pull_request={URL}",
        "events=checks_failed",
        "state=OPEN",
        f"head={A}",
        "checks: total=2 failing=1 pending=1 passing=0 cancelled=0 skipped=0",
        "Read the pull request for details.",
    ]
    assert run.posts[0]["created_by"] == "alice" and run.posts[0]["data"]["is_meta"] is True
    assert "third-party" not in json.dumps([result, run.posts])
    assert Path(run.reader.call_args.args[0]).is_dir()


@pytest.mark.parametrize(
    ("reads", "when", "events"),
    [
        ([GREEN, GREEN], "checks_passed", ["checks_passed"]),
        (
            [
                pr(),
                GREEN,
                pr(checks={"passing": 6, "total": 6}),
                pr(checks={"passing": 6, "total": 6}),
            ],
            "checks_passed",
            ["checks_passed"],
        ),
        (
            [pr(), FAIL, FAIL, pr(head_sha=B, checks={"failing": 1}), MERGED],
            "checks_failed",
            ["checks_failed", "checks_failed", "merged"],
        ),
        (
            [pr(), FAIL, pr(), FAIL, MERGED],
            "checks_failed",
            ["checks_failed", "checks_failed", "merged"],
        ),
        ([GREEN, GREEN, ERROR, GREEN, MERGED], "checks_passed", ["checks_passed", "merged"]),
        (
            [GREEN, GREEN, pr(checks={"total": 6, "passing": 6}), MERGED],
            "checks_passed",
            ["checks_passed", "merged"],
        ),
        (
            [pr(), pr(checks={"failing": "third-party text"}), FAIL],
            "checks_failed",
            ["checks_failed"],
        ),
        ([pr(), pr(checks={"total": 1, "cancelled": 1})], "checks_failed", ["checks_failed"]),
        ([pr(), pr(merge_state_status="DIRTY")], "checks_failed", ["conflict"]),
    ],
)
async def test_transitions(run, reads, when, events):
    result = await run.start(*reads, wake_on=[when, "conflict"], repeat=reads[-1] == MERGED)
    wakes = await run.finish(result)
    assert [
        next(line[7:] for line in msg.splitlines() if line.startswith("events=")) for msg in wakes
    ] == events
    assert run.reader.call_count == len(reads)
    if any(r.get("pr", {}).get("head_sha") == B for r in reads if r.get("pr")):
        assert f"head={B}" in wakes[1]


@pytest.mark.parametrize(
    ("baseline", "wake_on", "event"),
    [
        (FAIL, ["checks_failed"], "checks_failed"),
        (MERGED, ["approved"], "merged"),
        (pr(state="CLOSED"), [], "closed"),
        (
            pr(reviewers=[{"state": "APPROVED"}, {"state": "CHANGES_REQUESTED"}]),
            ["changes_requested"],
            "changes_requested",
        ),
    ],
)
async def test_already_met_sets_nothing(run, baseline, wake_on, event):
    result = await run.start(baseline, wake_on=wake_on, note=None)
    assert result["status"] == "already_met" and event in result["events"]
    assert watch.active_watch_count(SESSION) == 0 and not run.posts


@pytest.mark.parametrize("review", [False, True])
async def test_new_comment_or_line_only_review(run, review):
    def comment(author, day):
        return {"author": author, "created_at": f"2026-09-{day:02}T12:00:00Z"}

    def snapshot(*comments, reviewers=None):
        return pr(author="Alice", comments=list(comments), reviewers=reviewers or [])

    new = comment("bob", 5)
    reviewer = _shape_reviewers(
        {
            "latestReviews": [
                {
                    "author": {"login": "bob"},
                    "state": "COMMENTED",
                    "submittedAt": new["created_at"],
                    "body": "",
                }
            ]
        }
    )
    result = await run.start(
        snapshot(comment("bob", 3)),
        snapshot(comment("alice", 4)),
        snapshot(comment("bob", 2)),
        snapshot(reviewers=reviewer) if review else snapshot(new),
        wake_on=["commented"],
    )
    [wake] = await run.finish(result)
    assert "events=commented" in wake and "bob" not in wake and run.reader.call_count == 4


async def test_read_errors_and_rate_limit(run):
    result = await run.start(pr(), ERROR, ERROR, LIMIT, ERROR, ERROR, ERROR)
    [wake] = await run.finish(result)
    assert " failed]" in wake and run.reader.call_count == 7
    assert run.delays == [60, 60, 60, 600, 60, 60]


async def test_deadline_bounds_rate_limit_backoff(run):
    result = await run.start(pr(), LIMIT, deadline_seconds=120)
    [wake] = await run.finish(result)
    assert " expired]" in wake and "state=OPEN" in wake and run.delays == [60, 60]


@pytest.mark.parametrize(
    ("source", "reason"),
    [
        (ERROR, "unavailable"),
        (LIMIT, "rate limited"),
        ({"pr": None, "pr_read_reason": "forbidden"}, "forbidden"),
    ],
)
async def test_first_read_failure(run, source, reason):
    result = await run.start(source)
    assert reason in result["error"] and "third-party" not in result["error"]
    assert watch.active_watch_count(SESSION) == 0


async def test_missing_fields_and_shared_cancel(run):
    incomplete = {"pr": {"state": "OPEN", "checks": {"total": 5}}}
    assert (await run.start(incomplete, wake_on=["checks_passed"]))["not_reported"] == [
        "checks_passed"
    ]
    unavailable = pr(checks_supported=False)
    assert (await run.start(unavailable, wake_on=["approved", "checks_passed"]))[
        "not_reported"
    ] == ["approved", "checks_passed"]
    mixed = await run.start(pr(), wake_on=["checks_failed", "approved"])
    assert mixed["not_reported"] == ["approved"]
    cancelled = json.loads(
        await execute_tool(
            tool_name="sys_watch_cancel",
            arguments=json.dumps({"watch_id": mixed["watch_id"]}),
            conversation_id=SESSION,
        )
    )
    assert cancelled["status"] == "cancelled" and watch.active_watch_count(SESSION) == 0


@pytest.mark.parametrize(
    ("code", "reads"),
    [
        (503, [pr(), FAIL]),
        (409, [pr(), FAIL]),
        ("unreached", [pr(), FAIL, FAIL]),
        ("unreached", [pr(), *[ERROR] * 5, ERROR]),
    ],
)
async def test_transient_delivery_retries_identical_event(run, code, reads):
    run.responses.extend([code, 202])
    await run.finish(await run.start(*reads))
    assert (
        len(run.posts) == 2
        and run.posts[0] == run.posts[1]
        and run.reader.call_count == len(reads)
    )
    assert len(bytes.fromhex(run.posts[0]["data"]["stable_id"])) == 16


@pytest.mark.parametrize("refusal", [403, "not_run"])
async def test_permanent_refusal_ends_wait(run, refusal):
    run.responses.append(refusal)
    await run.finish(await run.start(pr(), FAIL, repeat=True))
    assert len(run.posts) == 1 and run.reader.call_count == 2


async def test_disabled_feature_refuses_and_ends_wait(run):
    run.enabled = False
    assert "not enabled" in (await run.start())["error"] and not run.reader.called
    run.enabled = True
    invalidate_server_features(run.client)
    result = await run.start(pr())
    run.enabled = False
    journal_tools._server_features[run.client].fetched_at -= 61
    [wake] = await run.finish(result)
    assert "server turned waits off" in wake and run.reader.call_count == 1


async def test_cap_is_shared_before_baseline(run, monkeypatch):
    result = await run.start(pr())
    monkeypatch.setattr(watch, "MAX_WATCHERS_PER_SESSION", 1)
    assert "limit" in (await run.start())["error"]
    assert run.reader.call_count == 1 and watch.active_watch_count(SESSION) == 1
    assert app.cancel_timer(SESSION, result["watch_id"])
