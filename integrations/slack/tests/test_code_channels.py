"""Slack code channels: one session per channel, shared by everyone in it.

Same harness as ``test_restart_abandoned_turn.py``: the real service and
``SQLiteStore``, a recording Slack client, and an in-file Omnigent client.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest
from fakes import RecordingSlackClient
from omnigent_slack.code_channels import NOT_CODE_CHANNEL_TTL_S, CodeChannelDetector
from omnigent_slack.models import CODE_CHANNEL_THREAD_TS, ThreadKey, UserConfig
from omnigent_slack.omnigent import SessionActivity, SessionInfo
from omnigent_slack.service import _CODE_CHANNEL_BUSY_TEXT, SlackOmnigentService
from omnigent_slack.store import SQLiteStore

TEAM = "T1"
CODE = "C0DE"
PLAIN = "CPLAIN"
BOT = "UBOT"
OWNER = "UOWNER"
OTHER = "UOTHER"


class CodeChannelSlackClient(RecordingSlackClient):
    """Reports ``CODE`` as a code channel started by ``OWNER``; records status calls."""

    def __init__(self) -> None:
        super().__init__()
        self.info_calls: list[str] = []
        self.statuses: list[tuple[str, str]] = []

    async def conversations_info(self, *, channel: str) -> dict[str, Any]:
        self.info_calls.append(channel)
        properties: dict[str, Any] = {}
        if channel == CODE:
            properties = {
                "record_channel": {"record_type": "agent_channel"},
                "agent_session": {"encoded_initiator_user_id": OWNER},
            }
        return {"ok": True, "channel": {"id": channel, "properties": properties}}

    async def api_call(self, method: str, *, json: dict[str, Any]) -> dict[str, Any]:
        assert method == "agents.sessions.setStatus"
        self.statuses.append((json["channel_id"], json["status"]))
        return {"ok": True}


class GatedOmnigentClient:
    """Answers each turn once ``release`` is set; records prompts and interrupts."""

    def __init__(self) -> None:
        self.created: list[str] = []
        self.turns: list[tuple[str, str]] = []
        self.interrupted: list[str] = []
        self.turn_underway = asyncio.Event()
        self.release = asyncio.Event()
        self.release.set()

    async def get_session_activity(self, session_id: str) -> SessionActivity:
        return SessionActivity(status="idle", pending_elicitation=False)

    async def get_session_info(self, session_id: str) -> SessionInfo:
        return SessionInfo(harness="claude-native", agent_name="debby")

    async def create_session(
        self, agent_id: str, title: str, *, host_type: str = "external"
    ) -> str:
        self.created.append(title)
        return "conv_1"

    async def launch_runner(
        self, session_id: str, *, workspace: str, host_id: str | None = None
    ) -> str:
        return "runner_1"

    async def latest_assistant_message(self, session_id: str) -> tuple[str, str] | None:
        return None

    async def interrupt_session(self, session_id: str) -> None:
        self.interrupted.append(session_id)
        self.release.set()

    async def run_turn(
        self,
        session_id: str,
        text: str,
        *,
        workspace: str | None = None,
        host_id: str | None = None,
        host_type: str = "external",
    ) -> AsyncIterator[dict[str, Any]]:
        self.turns.append((session_id, text))
        self.turn_underway.set()
        await self.release.wait()
        yield {"type": "response.output_text.delta", "delta": "done"}
        yield {"type": "response.completed", "response": {"status": "completed"}}


class _Pool:
    def __init__(self, client: GatedOmnigentClient) -> None:
        self._client = client
        self.users: list[str] = []

    async def get(self, server_url: str, user_id: str = "") -> GatedOmnigentClient:
        self.users.append(user_id)
        return self._client


class _Setup:
    async def prompt_unconfigured(self, *args: Any, **kwargs: Any) -> None:
        raise AssertionError("setup prompt for a configured owner")


async def _service(
    tmp_path: Path, *, enabled: bool = True
) -> tuple[SlackOmnigentService, GatedOmnigentClient, _Pool]:
    store = SQLiteStore(tmp_path / "store.sqlite3")
    await store.initialize()
    await store.upsert_user_config(
        TEAM,
        OWNER,
        UserConfig(agent_id="ag_1", agent_name="debby", workspace="/tmp/ws", host_id="h1"),
    )
    omnigent = GatedOmnigentClient()
    pool = _Pool(omnigent)
    service = SlackOmnigentService(
        store=store,
        pool=pool,  # type: ignore[arg-type]
        setup=_Setup(),  # type: ignore[arg-type]
        server_url="http://omnigent.test",
        bot_user_id=BOT,
        code_channels=CodeChannelDetector() if enabled else None,
    )
    return service, omnigent, pool


async def _wait_for_turns(service: SlackOmnigentService) -> None:
    await asyncio.wait_for(
        asyncio.gather(*list(service._turn_tasks), return_exceptions=True), timeout=10
    )


def _message(ts: str, user: str, text: str, **extra: Any) -> dict[str, Any]:
    return {"channel": CODE, "ts": ts, "user": user, "text": text, **extra}


async def test_top_level_message_without_mention_starts_the_channel_session(
    tmp_path: Path,
) -> None:
    service, omnigent, pool = await _service(tmp_path)
    slack = CodeChannelSlackClient()

    await service.handle_message(
        body={"team_id": TEAM, "event_id": "Ev1"},
        event=_message("100.1", OWNER, "fix the flaky test"),
        client=slack,
    )
    await _wait_for_turns(service)

    assert omnigent.turns == [("conv_1", f"<@{OWNER}>: fix the flaky test")]
    # Top-level reply: no thread_ts reaches Slack (slack_sdk drops None).
    assert slack.stream.start_kwargs["channel"] == CODE
    assert slack.stream.start_kwargs["thread_ts"] is None
    assert slack.statuses == [(CODE, "processing"), (CODE, "active")]
    record = await service._store.get_session(ThreadKey.for_code_channel(TEAM, CODE))
    assert record is not None and record.owner_user_id == OWNER
    assert pool.users and all(user.endswith(OWNER) for user in pool.users)


async def test_teammate_in_a_thread_continues_the_same_session_as_the_owner(
    tmp_path: Path,
) -> None:
    service, omnigent, pool = await _service(tmp_path)
    slack = CodeChannelSlackClient()
    await service.handle_message(
        body={"team_id": TEAM, "event_id": "Ev1"},
        event=_message("100.1", OWNER, "start"),
        client=slack,
    )
    await _wait_for_turns(service)

    await service.handle_message(
        body={"team_id": TEAM, "event_id": "Ev2"},
        # parent_user_id is the owner: outside a code channel this reply is refused.
        event=_message("100.2", OTHER, "also check CI", thread_ts="100.1", parent_user_id=OWNER),
        client=slack,
    )
    await _wait_for_turns(service)

    assert omnigent.created == [omnigent.created[0]]
    assert omnigent.turns[-1] == ("conv_1", f"<@{OTHER}>: also check CI")
    assert slack.stream.start_kwargs["thread_ts"] == "100.1"
    # The teammate's turn still runs with the owner's Omnigent login.
    assert all(user.endswith(OWNER) for user in pool.users)
    assert not slack.ephemerals


async def test_mention_runs_once_from_its_app_mention_copy(tmp_path: Path) -> None:
    service, omnigent, _pool = await _service(tmp_path)
    slack = CodeChannelSlackClient()
    event = _message("100.1", OWNER, f"<@{BOT}> ship it", client_msg_id="m1")

    await service.handle_message(body={"team_id": TEAM}, event=event, client=slack)
    await service.handle_app_mention(body={"team_id": TEAM}, event=event, client=slack)
    await _wait_for_turns(service)

    assert omnigent.turns == [("conv_1", f"<@{OWNER}>: ship it")]


async def test_message_during_a_turn_gets_a_private_busy_note(tmp_path: Path) -> None:
    service, omnigent, _pool = await _service(tmp_path)
    slack = CodeChannelSlackClient()
    omnigent.release.clear()
    await service.handle_message(
        body={"team_id": TEAM, "event_id": "Ev1"},
        event=_message("100.1", OWNER, "long task"),
        client=slack,
    )
    await asyncio.wait_for(omnigent.turn_underway.wait(), timeout=10)

    await service.handle_message(
        body={"team_id": TEAM, "event_id": "Ev2"},
        event=_message("100.2", OTHER, "and this?"),
        client=slack,
    )
    omnigent.release.set()
    await _wait_for_turns(service)

    assert len(omnigent.turns) == 1
    assert slack.ephemerals == [
        {"channel": CODE, "user": OTHER, "thread_ts": None, "text": _CODE_CHANNEL_BUSY_TEXT}
    ]


async def test_stop_interrupts_the_session_and_sets_it_active_once(tmp_path: Path) -> None:
    service, omnigent, _pool = await _service(tmp_path)
    slack = CodeChannelSlackClient()
    omnigent.release.clear()
    await service.handle_message(
        body={"team_id": TEAM, "event_id": "Ev1"},
        event=_message("100.1", OWNER, "long task"),
        client=slack,
    )
    await asyncio.wait_for(omnigent.turn_underway.wait(), timeout=10)

    await service.handle_agent_session_stopped(
        body={"team_id": TEAM}, event={"channel": CODE, "user": OTHER}, client=slack
    )
    await _wait_for_turns(service)

    assert omnigent.interrupted == ["conv_1"]
    assert slack.statuses == [(CODE, "processing"), (CODE, "active")]


async def test_stop_in_a_channel_without_a_session_does_nothing(tmp_path: Path) -> None:
    service, omnigent, _pool = await _service(tmp_path)
    slack = CodeChannelSlackClient()

    await service.handle_agent_session_stopped(
        body={"team_id": TEAM}, event={"channel": CODE, "user": OWNER}, client=slack
    )

    assert omnigent.interrupted == []
    assert slack.statuses == []


@pytest.mark.parametrize("enabled", [True, False])
async def test_ordinary_channel_messages_keep_being_ignored(tmp_path: Path, enabled: bool) -> None:
    service, omnigent, _pool = await _service(tmp_path, enabled=enabled)
    slack = CodeChannelSlackClient()

    for index in range(2):
        await service.handle_message(
            body={"team_id": TEAM, "event_id": f"Ev{index}"},
            event={"channel": PLAIN, "ts": f"100.{index}", "user": OWNER, "text": "hi"},
            client=slack,
        )

    assert omnigent.turns == []
    assert not slack.statuses
    # Enabled: one conversations.info per channel, cached. Disabled: no Slack calls.
    assert slack.info_calls == ([PLAIN] if enabled else [])


async def test_code_channel_messages_are_ignored_when_not_enabled(tmp_path: Path) -> None:
    service, omnigent, _pool = await _service(tmp_path, enabled=False)
    slack = CodeChannelSlackClient()

    await service.handle_message(
        body={"team_id": TEAM, "event_id": "Ev1"},
        event=_message("100.1", OWNER, "hello"),
        client=slack,
    )

    assert omnigent.turns == []
    assert slack.info_calls == []


async def test_detector_asks_again_after_the_negative_cache_expires() -> None:
    now = [0.0]
    detector = CodeChannelDetector(clock=lambda: now[0])
    slack = CodeChannelSlackClient()

    assert not await detector.is_code_channel(slack, PLAIN)
    assert not await detector.is_code_channel(slack, PLAIN)
    now[0] = NOT_CODE_CHANNEL_TTL_S + 1
    assert not await detector.is_code_channel(slack, PLAIN)
    assert await detector.is_code_channel(slack, CODE)
    assert await detector.is_code_channel(slack, CODE)

    assert slack.info_calls == [PLAIN, PLAIN, CODE]
    assert detector.initiator(CODE) == OWNER


def test_code_channel_key_is_one_session_whatever_the_reply_thread() -> None:
    top = ThreadKey.for_code_channel(TEAM, CODE)
    threaded = ThreadKey.for_code_channel(TEAM, CODE, reply_thread="100.1")

    assert top == threaded and hash(top) == hash(threaded)
    assert top.thread_ts == CODE_CHANNEL_THREAD_TS
    assert top.reply_ts is None and threaded.reply_ts == "100.1"
    assert ThreadKey(TEAM, CODE, "100.1").reply_ts == "100.1"
