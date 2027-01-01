"""The ids that name each watched event's item and occurrence, which never change, and the
Jira link built from an issue's key.

A rule watcher's first line carries them, and the providers' page parsers take them by the
same rules; a GitHub user id filter takes its value by ``NUMBER`` too. The parsers and the
providers' table both build Jira links with ``browse_url``. This module imports neither, so
both can import it.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import NamedTuple

#: Providers whose item numbers are unique only within their source, as GitHub's per repository.
SOURCE_SCOPED_ITEM_IDS: frozenset[str] = frozenset({"github"})

#: A provider's numeric id, such as a Jira history id or a GitHub user id.
NUMBER = r"[1-9][0-9]{0,19}"
_UUID = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"


class Ids(NamedTuple):
    item: str
    occurrence: str


@dataclass(frozen=True)
class EventIds:
    """How one event's occurrences are named."""

    #: The pattern of the event's own id, which its first line carries after the event; None
    #: where the item alone names its occurrence, as an opened issue's number does.
    token: str | None = None
    #: Whether that id names the item too, as a Linear issue's UUID does, rather than only
    #: the occurrence, as a Jira history id does.
    token_names_item: bool = False
    #: The event whose identity this one's occurrences take, where one feed lists both.
    identity_event: str | None = None

    def carries(self, token: str | None) -> bool:
        """Whether a first line carrying *token* (None for none) carries this event's id."""
        if self.token is None or token is None:
            return self.token is None and token is None
        return re.fullmatch(self.token, token) is not None

    def ids(self, token: str | None, item: str | None = None) -> Ids:
        """The item and occurrence ids from the event's own id *token* and the *item* a
        forward or page names, which is needed unless the token names it."""
        named = token if self.token_names_item else item
        if named is None:
            raise ValueError("An occurrence needs the id that names its item")
        return Ids(named, named if token is None else token)


#: Each rule provider's events, by the names CAPABILITIES gives them.
EVENT_IDS: dict[str, dict[str, EventIds]] = {
    "jira": {
        "issue_created": EventIds(NUMBER, token_names_item=True),
        "assignee_changed": EventIds(NUMBER),
    },
    "linear": {"issue_created": EventIds(_UUID, token_names_item=True)},
    "github": {
        "issue_opened": EventIds(),
        # The issues feed lists pull requests too, so one opens once whichever event names it.
        "pr_opened": EventIds(identity_event="issue_opened"),
        "review_requested": EventIds(NUMBER),
    },
    "pagerduty": {"incident_created": EventIds(r"[A-Z0-9]{1,32}", token_names_item=True)},
}


def browse_url(browse_base_url: str, key: str) -> str:
    """The browse page of the issue *key* on the Jira site *browse_base_url*."""
    return f"{browse_base_url.rstrip('/')}/browse/{key}"


def identity_event(provider: str, event: str) -> str:
    """The event an occurrence's identity names: its own, or the one it shares."""
    ids = EVENT_IDS.get(provider, {}).get(event)
    return ids.identity_event if ids is not None and ids.identity_event else event
