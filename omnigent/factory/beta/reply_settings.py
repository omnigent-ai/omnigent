"""Each connection's reply settings, read from its stored document in one place."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import asdict, dataclass
from typing import TYPE_CHECKING, Any

from fastapi import Request
from fastapi.exceptions import RequestValidationError
from pydantic import BaseModel, ConfigDict, StrictBool, ValidationError

from omnigent.factory.managed_tasks import ConnectionProvider
from omnigent.server.preference_requests import read_preference_payload

if TYPE_CHECKING:
    from omnigent.factory.runtime import FactoryRuntime

#: "Allow Lead to reply" is on for a connection that never saved it.
ALLOW_LEAD_REPLY_DEFAULT = True
#: The stored key for "Post as @omni", Slack's existing one; a link that never saved it
#: posts as the bot.
_POST_AS_BOT_KEY = "reply_as_bot"
#: What the Lead is told when "Allow Lead to reply" is off for a connection.
REPLIES_OFF = "The project owner turned off Lead replies through this connection; do not post."
#: A saved body is three booleans, far under this cap.
REPLY_SETTINGS_MAX_BYTES = 4 * 1024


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


class ReplySettingsBody(BaseModel):
    """A full replace of a connection's reply settings; any other key is refused."""

    model_config = ConfigDict(extra="forbid")

    allow_lead_reply: StrictBool
    ask_ticket_link: StrictBool


class SlackReplySettingsBody(ReplySettingsBody):
    post_as_bot: StrictBool


async def read_reply_settings_body[Body: ReplySettingsBody](
    request: Request,
    model: type[Body],
    *,
    limit: int = REPLY_SETTINGS_MAX_BYTES,
    action: str = "Reply settings",
) -> Body:
    """The capped body, read once the owner gate has passed; a bad one gets FastAPI's 422."""
    payload = await read_preference_payload(request, limit, action=action)
    try:
        return model.model_validate_json(payload)
    except ValidationError as exc:
        # The raw input can be bytes and the context an exception, neither JSON-encodable.
        errors = exc.errors(include_url=False, include_input=False, include_context=False)
        raise RequestValidationError(
            [{**error, "loc": ("body", *error["loc"])} for error in errors]
        ) from None


def stored_reply_settings(
    provider: ConnectionProvider, requested: Mapping[str, bool]
) -> dict[str, bool]:
    """The document fields, as JSON booleans, that save *requested* as it will read."""
    names = {"post_as_bot": _POST_AS_BOT_KEY}
    settings = reply_settings(
        provider, {names.get(name, name): value for name, value in requested.items()}
    )
    stored = {
        "allow_lead_reply": settings.allow_lead_reply,
        "ask_ticket_link": settings.ask_ticket_link,
    }
    if provider.bot_sender:
        stored[_POST_AS_BOT_KEY] = settings.post_as_bot
    return stored
