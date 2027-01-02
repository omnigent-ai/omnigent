from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from omnigent_slack.events import HostType

# The stored thread_ts of a code channel's session: the whole channel is one session.
CODE_CHANNEL_THREAD_TS = "code-channel"


def event_is_dm(event: dict[str, object]) -> bool:
    """Whether a Slack event arrived via a 1:1 DM rather than a channel.

    Slack marks 1:1 DMs with ``channel_type == "im"``; their channel ids also
    start with ``"D"``. Used by the service's event routing to decide whether a
    plain message is actionable (DMs are; channel messages need an @-mention).
    """
    return event.get("channel_type") == "im" or str(event.get("channel") or "").startswith("D")


@dataclass(frozen=True, slots=True)
class ThreadKey:
    team_id: str
    channel_id: str
    # The session key: the thread's root message ts — the same in a channel and a
    # DM. One session per thread, so a new top-level message starts a new session
    # and a threaded reply reuses it. (A DM is treated exactly like a channel here,
    # NOT as one standing session per channel.)
    thread_ts: str
    # Code channel only (see ``for_code_channel``): the thread the current message
    # was posted in, or ``None`` for a top-level one. Not part of the session key.
    reply_thread: str | None = field(default=None, compare=False)
    code_channel: bool = field(default=False, compare=False)

    @classmethod
    def from_event(cls, team_id: str, event: dict[str, object]) -> ThreadKey:
        channel_id = str(event["channel"])
        thread_ts = str(event.get("thread_ts") or event["ts"])
        return cls(team_id=team_id, channel_id=channel_id, thread_ts=thread_ts)

    @classmethod
    def for_code_channel(
        cls, team_id: str, channel_id: str, reply_thread: str | None = None
    ) -> ThreadKey:
        """The key of a Slack code channel's one session, replying into *reply_thread*."""
        return cls(
            team_id=team_id,
            channel_id=channel_id,
            thread_ts=CODE_CHANNEL_THREAD_TS,
            reply_thread=reply_thread,
            code_channel=True,
        )

    @property
    def is_dm(self) -> bool:
        """Whether this key is for a 1:1 DM, by the channel id's ``D`` prefix.

        Slack 1:1 DM channels start with ``D`` (channels start with ``C``). This
        is a pure function of the channel, independent of the thread — a DM still
        maps one session per thread, like a channel.
        """
        return self.channel_id.startswith("D")

    @property
    def reply_ts(self) -> str | None:
        """The ``thread_ts`` to post replies under.

        Both channels and DMs key on the thread root ts, so replies thread under it
        in either case (a top-level message's own ts starts a new thread). In a code
        channel a reply goes where the message was: top-level (``None``, which
        slack_sdk drops) or into the message's thread.
        """
        return self.reply_thread if self.code_channel else self.thread_ts

    def display(self) -> str:
        return f"{self.team_id}:{self.channel_id}:{self.thread_ts}"


@dataclass(frozen=True, slots=True)
class UserConfig:
    """A Slack user's chosen agent, host, and workspace.

    The Omnigent server is operator-fixed (``OMNIGENT_SERVER_URL``), so it
    is not part of a user's config.

    ``host_type`` picks between the two ways a session gets a host. It is
    ``"managed"`` when the user chose a server-provisioned sandbox, and then
    ``host_id`` and ``workspace`` are empty — the server chooses both.
    """

    agent_id: str
    agent_name: str
    workspace: str
    host_id: str | None = None
    host_name: str | None = None
    host_type: HostType = "external"


@dataclass(frozen=True, slots=True)
class SessionRecord:
    """A Slack thread's Omnigent session and where it runs.

    ``host_type`` is recorded per session, not just per user: it decides whether
    a later turn on this thread may launch a runner, and it must survive both a
    bot restart and the user changing their setup mid-thread.
    """

    session_id: str
    owner_user_id: str | None
    host_id: str | None
    workspace: str | None
    host_type: HostType = "external"
    # Whether a bot process had a live turn stream for this thread that never
    # ended cleanly. Still True with no local stream = a restart/crash abandoned
    # the turn, so a busy report for it is a promise nobody can keep.
    turn_inflight: bool = False


@dataclass(frozen=True, slots=True)
class SlackTurn:
    key: ThreadKey
    text: str
    user_id: str
    create_if_missing: bool
    title: str
    slack_client: Any
    agent_id: str
    owner_user_id: str
    workspace: str | None = None
    host_id: str | None = None
    host_type: HostType = "external"
