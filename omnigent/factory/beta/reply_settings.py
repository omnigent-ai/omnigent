"""Each connection's reply settings, read from its stored document in one place."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import asdict, dataclass
from typing import TYPE_CHECKING, Any

from omnigent.factory.managed_tasks import ConnectionProvider

if TYPE_CHECKING:
    from omnigent.factory.runtime import FactoryRuntime

#: "Allow Lead to reply" is on for a connection that never saved it.
ALLOW_LEAD_REPLY_DEFAULT = True
#: The stored key for "Post as @omni", Slack's existing one; a link that never saved it
#: posts as the bot.
_POST_AS_BOT_KEY = "reply_as_bot"


@dataclass(frozen=True)
class ReplySettings:
    allow_lead_reply: bool
    ask_ticket_link: bool
    post_as_bot: bool


def _on(stored: Mapping[str, Any], key: str, default: bool) -> bool:
    # Only a JSON true is on; any other stored value is off.
    return stored.get(key, default) is True


def reply_settings(provider: ConnectionProvider, stored: Any) -> ReplySettings:
    """The effective settings: Ask and Post as @omni count only while replies are allowed.

    A document that isn't an object reads as all off, and reading never raises.
    """
    if not isinstance(stored, Mapping):
        return ReplySettings(False, False, False)
    allow = _on(stored, "allow_lead_reply", ALLOW_LEAD_REPLY_DEFAULT)
    return ReplySettings(
        allow_lead_reply=allow,
        ask_ticket_link=allow and _on(stored, "ask_ticket_link", False),
        post_as_bot=allow and provider.bot_sender and _on(stored, _POST_AS_BOT_KEY, True),
    )


def reply_view(
    provider: ConnectionProvider, stored: Any, factory: FactoryRuntime
) -> dict[str, Any]:
    """Every connection view's reply fields, the same for every reader.

    Post as @omni is available only where the deployment wires up a bot sender.
    """
    available = provider.bot_sender and factory.slack_reply_instructions is not None
    return {**asdict(reply_settings(provider, stored)), "post_as_bot_available": available}


def stored_reply_settings(
    provider: ConnectionProvider, requested: Mapping[str, bool]
) -> dict[str, bool]:
    """The document fields that save *requested*, as :func:`reply_settings` reads them.

    :raises ValueError: When *requested* sets Post as @omni for a provider without a bot.
    """
    if "post_as_bot" in requested and not provider.bot_sender:
        raise ValueError(f"A {provider.name} connection can't post as @omni")
    candidate = {
        "allow_lead_reply": requested.get("allow_lead_reply", ALLOW_LEAD_REPLY_DEFAULT),
        "ask_ticket_link": requested.get("ask_ticket_link", False),
        _POST_AS_BOT_KEY: requested.get("post_as_bot", True),
    }
    settings = reply_settings(provider, candidate)
    stored = {
        "allow_lead_reply": settings.allow_lead_reply,
        "ask_ticket_link": settings.ask_ticket_link,
    }
    if provider.bot_sender:
        stored[_POST_AS_BOT_KEY] = settings.post_as_bot
    return stored
