"""Built-in Slack access policy: reads only in listed channels.

:func:`slack_policy` gates the Slack MCP tools that take a Web API method and its
parameters (``slack_read_api_call``, ``slack_write_api_call`` and their batch
forms). It decides by the method, not by which tool carries it, so a history read
sent through the write tool is treated as a read:

- Reading messages (``conversations.history``, ``conversations.replies`` and the
  other methods in :data:`CHANNEL_READ_METHODS`) is allowed only in the channels
  the policy lists, and only in public ones unless ``allow_private`` is true.
- Looking up channels and people (:data:`LOOKUP_METHODS`) is allowed: it returns
  names and IDs, not messages.
- Posting (:data:`POST_METHODS`) is allowed unless ``allow_post`` is false.
- Every other method, such as ``search.messages``, is denied, because it is not
  limited to one channel.
- With ``allow_direct_messages``, the same message reads are also allowed in the
  caller's direct messages: a one-to-one direct message, whose ID starts with
  ``D``, and a group direct message once a lookup result has shown the ID is one.
  It names no people, so every direct message the caller is in is readable.

A channel may be listed by ID (``C0123ABCD``) or by name (``eng-support``). The
history methods take an ID, so a channel listed by name is readable once a lookup
result (one of :data:`CHANNEL_LOOKUP_METHODS`) has shown which ID has that name.
Without ``allow_private``, a channel listed by ID also waits for a lookup result,
which must show it is public: private channels and direct messages stay unread.
The session's ``session_state`` keeps each looked-up channel's name and ID with
what the lookup said about it, public or not, and an ID is readable only while the
channel is still listed: a result that shows the ID under a name the policy does
not list drops its entry. Every Slack policy on a session shares those entries, so a
policy that reads only public channels trusts an entry only when it says public,
whichever policy recorded it.

Like the Google policies, this enforces only at the Slack MCP tool-call boundary.
It does not cover a shell calling the Slack API with a token, or another tool
that wraps Slack under a different name.

YAML usage::

    policies:
      slack_guard:
        type: function
        function:
          path: omnigent.policies.builtins.slack.slack_policy
          arguments: {read_channels: ["eng-support", "C0123ABCD"]}
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from typing import Any

from omnigent.policies.builtins._tool_calls import (
    canonical_tool_name,
    deny,
    parse_result_payload,
    parse_tool_call,
)
from omnigent.policies.schema import PolicyEvent, PolicyResponse

# Session-state key for ``"<name>=<ID>=<visibility>"`` entries: a listed channel a
# lookup showed, and whether the lookup said it is public. The name stays with the
# ID so unlisting the channel revokes the ID.
CHANNEL_NAME_IDS_STATE_KEY = "slack_channel_name_ids"
# An entry's visibility: the lookup said the channel is public, or it did not.
_PUBLIC = "public"
_NOT_PUBLIC = "other"
# Entries kept per session, newest last. Only currently listed channels are kept, so
# the limit is reached only by a policy that lists more channels than this.
MAX_CHANNEL_NAME_IDS = 200
# Session-state key for the IDs of group direct messages a lookup showed, newest last.
DIRECT_MESSAGE_IDS_STATE_KEY = "slack_direct_message_ids"
MAX_DIRECT_MESSAGE_IDS = 200
# A lookup result longer than this teaches no group direct message, so decoding it never
# holds the interpreter for a whole conversation list. One conversation's own lookup fits.
MAX_DIRECT_MESSAGE_LOOKUP_CHARS = 256_000

# Server prefixes stripped to obtain the canonical tool name, longest first.
_DEFAULT_TOOL_PREFIXES: tuple[str, ...] = ("mcp__slack__", "slack__")

_SINGLE_CALL_TOOLS = frozenset({"slack_read_api_call", "slack_write_api_call"})
_BATCH_CALL_TOOLS = frozenset({"slack_batch_read_api_call", "slack_batch_write_api_call"})
# Tools that describe the API and call nothing.
_DOCUMENTATION_TOOLS = frozenset({"slack_get_api_info", "slack_get_service_info"})
_OWNED_PREFIX = "slack_"

# Methods that return one channel's messages or members, named by ``channel``.
CHANNEL_READ_METHODS = frozenset(
    {
        "conversations.history",
        "conversations.replies",
        "conversations.members",
        "chat.getPermalink",
        "pins.list",
        "reactions.get",
    }
)
# Lookups whose result names channels with their IDs.
CHANNEL_LOOKUP_METHODS = frozenset(
    {"conversations.info", "conversations.list", "users.conversations"}
)
# Methods that return names and IDs of channels, people or the workspace.
LOOKUP_METHODS = CHANNEL_LOOKUP_METHODS | frozenset(
    {
        "auth.test",
        "team.info",
        "users.info",
        "users.list",
        "users.lookupByEmail",
        "users.profile.get",
    }
)
# Methods that send or change the caller's own messages, reactions and uploads.
POST_METHODS = frozenset(
    {
        "chat.postMessage",
        "chat.postEphemeral",
        "chat.update",
        "chat.delete",
        "chat.scheduleMessage",
        "chat.meMessage",
        "reactions.add",
        "reactions.remove",
        "conversations.open",
        "files.getUploadURLExternal",
        "files.completeUploadExternal",
    }
)

# A channel, private channel or direct-message ID, e.g. ``C0123ABCD``.
_CHANNEL_ID = re.compile(r"^[CGD][A-Z0-9]{6,}$")
# A one-to-one direct message's ID, e.g. ``D0123ABCD``. Only those start with ``D``.
_DIRECT_MESSAGE_ID = re.compile(r"^D[A-Z0-9]{6,}$")
# Results that name the caller's conversations: the channel lookups, and opening a
# direct message, which returns the conversation it opened.
_DIRECT_MESSAGE_LOOKUP_METHODS = CHANNEL_LOOKUP_METHODS | {"conversations.open"}


@dataclass(frozen=True)
class _SlackConfig:
    """
    Resolved configuration passed to the decision helpers.

    :param channel_ids: IDs of the channels listed by ID.
    :param channel_names: Lowercase names of the channels listed by name.
    :param allow_post: Whether posting is allowed.
    :param allow_private: Whether listed private channels and direct messages are readable.
    :param allow_direct_messages: Whether the caller's direct messages are readable.
    :param deny_reason: Reason prefix for DENY decisions.
    """

    channel_ids: frozenset[str]
    channel_names: frozenset[str]
    allow_post: bool
    allow_private: bool
    allow_direct_messages: bool
    deny_reason: str


def _split_channels(read_channels: list[str] | None) -> tuple[frozenset[str], frozenset[str]]:
    """
    Split the listed channels into IDs and lowercase names.

    :param read_channels: Entries such as ``"C0123ABCD"``, ``"#eng"`` or ``"eng"``.
    :returns: ``(ids, names)``; blank and non-string entries are dropped.
    """
    ids: set[str] = set()
    names: set[str] = set()
    for entry in read_channels or []:
        if not isinstance(entry, str):
            continue
        channel = entry.strip().removeprefix("#")
        if _CHANNEL_ID.match(channel):
            ids.add(channel)
        elif channel:
            names.add(channel.lower())
    return frozenset(ids), frozenset(names)


def _method_calls(canonical: str, args: dict[str, Any]) -> list[tuple[object, object]] | None:  # type: ignore[explicit-any]
    """
    The ``(method, params)`` pairs one tool call makes.

    :param canonical: Canonical tool name, e.g. ``"slack_batch_read_api_call"``.
    :param args: The tool's arguments.
    :returns: One pair for a single call, one per entry for a batch, or ``None``
        when a batch's parameters are not a list.
    """
    method = args.get("endpoint")
    if canonical in _SINGLE_CALL_TOOLS:
        return [(method, args.get("params"))]
    batch = args.get("batch_params")
    if not isinstance(batch, list):
        return None
    return [(method, params) for params in batch]


def _readable_channel_ids(event: PolicyEvent, config: _SlackConfig) -> set[str]:
    """
    Every channel ID the session may read: looked-up listed channels, plus the
    channels listed by ID when private ones are allowed.

    :param event: The policy event, for its ``session_state``.
    :param config: Resolved configuration.
    :returns: The readable channel IDs.
    """
    readable = set(config.channel_ids) if config.allow_private else set()
    learned = (event.get("session_state") or {}).get(CHANNEL_NAME_IDS_STATE_KEY)
    for entry in learned if isinstance(learned, list) else []:
        if not isinstance(entry, str) or not _is_listed(entry, config):
            continue
        _, channel_id, visibility = _entry_fields(entry)
        # Another Slack policy may have recorded the entry, so its visibility decides.
        if config.allow_private or visibility == _PUBLIC:
            readable.add(channel_id)
    if config.allow_direct_messages:
        readable.update(_known_direct_message_ids(event))
    return readable


def _known_direct_message_ids(event: PolicyEvent) -> list[str]:
    """
    The group direct messages a lookup has shown this session, oldest first.

    :param event: The policy event, for its ``session_state``.
    :returns: Their IDs, e.g. ``["C0GROUPDM01"]``.
    """
    known = (event.get("session_state") or {}).get(DIRECT_MESSAGE_IDS_STATE_KEY)
    return [
        channel_id
        for channel_id in (known if isinstance(known, list) else [])
        if isinstance(channel_id, str) and _CHANNEL_ID.match(channel_id)
    ]


def _entry_fields(entry: str) -> tuple[str, str, str]:
    """
    Split a state entry into its name, channel ID and visibility.

    :param entry: A state entry, e.g. ``"eng-support=C0123ABCD=public"``.
    :returns: ``(name, channel_id, visibility)``; a missing field is ``""``.
    """
    name, _, rest = entry.partition("=")
    channel_id, _, visibility = rest.partition("=")
    return name, channel_id, visibility


def _is_listed(entry: str, config: _SlackConfig) -> bool:
    """
    Whether a state entry names a channel the policy still lists.

    :param entry: A state entry, e.g. ``"eng-support=C0123ABCD=public"``.
    :param config: Resolved configuration.
    :returns: ``True`` when its name or its ID is listed and the ID is well formed.
    """
    name, channel_id, _ = _entry_fields(entry)
    listed = name in config.channel_names or channel_id in config.channel_ids
    return listed and bool(_CHANNEL_ID.match(channel_id))


def _is_public(channel: dict[str, Any]) -> bool:  # type: ignore[explicit-any]
    """
    Whether a looked-up channel object says it is a public channel.

    :param channel: A Slack conversation object, e.g.
        ``{"id": "C0123ABCD", "name": "eng-support", "is_private": false}``.
    :returns: ``True`` only when it says so; an object without ``is_private`` is not.
    """
    if channel.get("is_private") is not False:
        return False
    if channel.get("is_im") or channel.get("is_mpim") or channel.get("is_group"):
        return False
    channel_id = channel.get("id")
    return isinstance(channel_id, str) and channel_id.startswith("C")


def _method_denial(
    method: object, params: object, readable: set[str], config: _SlackConfig
) -> str | None:
    """
    Why one API method call is refused, or ``None`` when it is allowed.

    :param method: The Web API method, e.g. ``"conversations.history"``.
    :param params: The method's parameters, e.g. ``{"channel": "C0123ABCD"}``.
    :param readable: Channel IDs the session may read.
    :param config: Resolved configuration.
    :returns: The denial text, or ``None``.
    """
    if not isinstance(method, str) or not method:
        return "The call names no Slack API method."
    if method in LOOKUP_METHODS:
        return None
    if method in POST_METHODS:
        return None if config.allow_post else "Posting to Slack is not permitted."
    if method not in CHANNEL_READ_METHODS:
        return f"The method {method!r} is not limited to one channel."
    channel = params.get("channel") if isinstance(params, dict) else None
    if isinstance(channel, str) and channel in readable:
        return None
    if config.allow_direct_messages:
        if isinstance(channel, str) and _DIRECT_MESSAGE_ID.match(channel):
            return None
        return (
            "Reading is limited to direct messages and this policy's channels. A group "
            "direct message becomes readable after a lookup, such as conversations.info "
            "with its ID, shows it is one."
        )
    if not config.allow_private:
        return (
            "Reading is limited to this policy's public channels. A listed channel "
            "becomes readable after a channel lookup, such as conversations.info with "
            "its ID, shows it is public."
        )
    if config.channel_names:
        return (
            "Reading is limited to this policy's channels. A channel listed by name "
            "becomes readable after a channel lookup, such as conversations.info with "
            "its ID, returns it."
        )
    return "Reading is limited to this policy's channels."


def _decide_tool_call(
    event: PolicyEvent, prefixes: tuple[str, ...], config: _SlackConfig
) -> PolicyResponse | None:
    """
    Apply the Slack rules to one ``tool_call`` event.

    :param event: The ``tool_call`` policy event.
    :param prefixes: Server prefixes to strip for canonicalization.
    :param config: Resolved configuration.
    :returns: A DENY response, or ``None`` to abstain.
    """
    parsed = parse_tool_call(event, prefixes)
    if parsed is None:
        return None
    canonical = parsed.canonical
    if canonical in _DOCUMENTATION_TOOLS:
        return None
    if canonical not in _SINGLE_CALL_TOOLS and canonical not in _BATCH_CALL_TOOLS:
        if canonical.startswith(_OWNED_PREFIX):
            return deny(f"{config.deny_reason} Tool {parsed.raw_tool!r} is not permitted.")
        return None
    calls = _method_calls(canonical, parsed.args)
    if calls is None:
        return deny(f"{config.deny_reason} The batch has no list of parameters.")
    readable = _readable_channel_ids(event, config)
    for method, params in calls:
        denial = _method_denial(method, params, readable, config)
        if denial is not None:
            return deny(f"{config.deny_reason} {denial}")
    return None


def _channels_in(payload: object) -> Iterator[dict[str, Any]]:  # type: ignore[explicit-any]
    """
    The channel objects in a lookup result.

    :param payload: A parsed channel lookup result, or a list of them from a batch.
    :returns: Each channel object found.
    """
    if isinstance(payload, list):
        for item in payload:
            yield from _channels_in(item)
        return
    if not isinstance(payload, dict):
        return
    channel = payload.get("channel")
    if isinstance(channel, dict):
        yield channel
    channels = payload.get("channels")
    if isinstance(channels, list):
        yield from (item for item in channels if isinstance(item, dict))
    # A batch result nests each call's own result.
    for key in ("results", "result"):
        nested = payload.get(key)
        if isinstance(nested, (list, dict)):
            yield from _channels_in(nested)
        elif isinstance(nested, str):
            yield from _channels_in(parse_result_payload(nested))


class _LookupResult:
    """
    The conversation objects in a ``tool_result`` event, decoded at most once however
    many recorders read them.

    :param data: The event's raw ``data``.
    """

    def __init__(self, data: object) -> None:
        self._data = data
        self._channels: list[dict[str, Any]] | None = None  # type: ignore[explicit-any]

    def channels(self) -> list[dict[str, Any]]:  # type: ignore[explicit-any]
        """
        Decode the result and return its conversation objects.

        :returns: Each conversation object found; empty when the result holds none.
        """
        if self._channels is None:
            self._channels = list(_channels_in(parse_result_payload(self._data)))
        return self._channels

    def channels_if_small(self) -> list[dict[str, Any]] | None:  # type: ignore[explicit-any]
        """
        The same objects, unless that would mean decoding a large result just for this.

        :returns: The conversation objects, or ``None`` for a result that is not decoded
            yet and is longer than :data:`MAX_DIRECT_MESSAGE_LOOKUP_CHARS`.
        """
        if self._channels is None:
            inner = self._data
            if isinstance(inner, dict) and "result" in inner:
                inner = inner["result"]
            # Only text needs decoding; a structured result is read as it is.
            if isinstance(inner, str) and len(inner) > MAX_DIRECT_MESSAGE_LOOKUP_CHARS:
                return None
        return self.channels()


def _record_looked_up_channels(
    event: PolicyEvent,
    prefixes: tuple[str, ...],
    config: _SlackConfig,
    result: _LookupResult,
) -> PolicyResponse | None:
    """
    Record the listed channels a lookup result shows, each with whether the result
    said it is public. A newer result replaces what an older one said.

    :param event: A ``tool_result`` event.
    :param prefixes: Server prefixes for canonicalization.
    :param config: Resolved configuration.
    :param result: The event's result, decoded here on first use.
    :returns: ALLOW with a SET ``state_updates`` entry when the kept channels change,
        or ``None``.
    """
    # Channels listed by ID need no lookup when private ones are readable.
    if not config.channel_names and (config.allow_private or not config.channel_ids):
        return None
    raw_tool = event.get("target")
    request = event.get("request_data")
    if not isinstance(raw_tool, str) or not isinstance(request, dict):
        return None
    canonical = canonical_tool_name(raw_tool, prefixes)
    if canonical not in _SINGLE_CALL_TOOLS and canonical not in _BATCH_CALL_TOOLS:
        return None
    arguments = request.get("arguments")
    method = arguments.get("endpoint") if isinstance(arguments, dict) else None
    if method not in CHANNEL_LOOKUP_METHODS:
        return None
    found: dict[str, str] = {}
    observed: set[str] = set()
    for channel in result.channels():
        channel_id = channel.get("id")
        if not isinstance(channel_id, str) or not _CHANNEL_ID.match(channel_id):
            continue
        observed.add(channel_id)
        name = channel.get("name")
        visibility = _PUBLIC if _is_public(channel) else _NOT_PUBLIC
        entry = f"{name.lower() if isinstance(name, str) else ''}={channel_id}={visibility}"
        if _is_listed(entry, config):
            found[channel_id] = entry
    learned = (event.get("session_state") or {}).get(CHANNEL_NAME_IDS_STATE_KEY)
    known = (
        [entry for entry in learned if isinstance(entry, str)] if isinstance(learned, list) else []
    )
    # Entries for channels no longer listed are dropped here, so the state stays
    # bounded. A channel the result shows again keeps its place with what it says
    # now, and is dropped when its name there is one the policy does not list.
    listed = []
    for entry in known:
        channel_id = _entry_fields(entry)[1]
        if not _is_listed(entry, config):
            continue
        if channel_id in found:
            listed.append(found.pop(channel_id))
        elif channel_id not in observed:
            listed.append(entry)
    kept = (listed + sorted(found.values()))[-MAX_CHANNEL_NAME_IDS:]
    if kept == known:
        return None
    return {
        "result": "ALLOW",
        "state_updates": [{"key": CHANNEL_NAME_IDS_STATE_KEY, "action": "set", "value": kept}],
    }


def _record_direct_messages(
    event: PolicyEvent, prefixes: tuple[str, ...], result: _LookupResult
) -> PolicyResponse | None:
    """
    Record the group direct messages a lookup result shows, and forget an ID a later
    result shows is something else. One-to-one direct messages need no record:
    their IDs say what they are. A large result is not decoded for this, so it
    teaches nothing.

    :param event: A ``tool_result`` event.
    :param prefixes: Server prefixes for canonicalization.
    :param result: The event's result, decoded here on first use when it is small.
    :returns: ALLOW with a SET ``state_updates`` entry when the kept IDs change,
        or ``None``.
    """
    raw_tool = event.get("target")
    request = event.get("request_data")
    if not isinstance(raw_tool, str) or not isinstance(request, dict):
        return None
    canonical = canonical_tool_name(raw_tool, prefixes)
    if canonical not in _SINGLE_CALL_TOOLS and canonical not in _BATCH_CALL_TOOLS:
        return None
    arguments = request.get("arguments")
    method = arguments.get("endpoint") if isinstance(arguments, dict) else None
    if method not in _DIRECT_MESSAGE_LOOKUP_METHODS:
        return None
    channels = result.channels_if_small()
    if channels is None:
        return None
    shown: dict[str, bool] = {}
    for channel in channels:
        channel_id = channel.get("id")
        if isinstance(channel_id, str) and _CHANNEL_ID.match(channel_id):
            shown[channel_id] = channel.get("is_mpim") is True
    known = _known_direct_message_ids(event)
    # An ID the result shows again moves to the end, or is dropped when it is no longer one.
    kept = [channel_id for channel_id in known if channel_id not in shown]
    kept += sorted(channel_id for channel_id, is_group in shown.items() if is_group)
    kept = kept[-MAX_DIRECT_MESSAGE_IDS:]
    if kept == known:
        return None
    return {
        "result": "ALLOW",
        "state_updates": [{"key": DIRECT_MESSAGE_IDS_STATE_KEY, "action": "set", "value": kept}],
    }


def slack_policy(
    *,
    read_channels: list[str] | None = None,
    allow_post: bool = True,
    allow_private: bool = False,
    allow_direct_messages: bool = False,
    tool_prefixes: list[str] | None = None,
    deny_reason: str = "Slack operation blocked by policy.",
) -> Callable[[PolicyEvent], PolicyResponse | None]:
    """
    Build a Slack access policy callable.

    :param read_channels: Channels whose messages may be read, by ID or name,
        e.g. ``["C0123ABCD", "eng-support"]``. ``None`` or empty allows none.
    :param allow_post: Whether the agent may post, edit and react. Default ``True``.
    :param allow_private: Whether listed private channels and direct messages may
        be read. Default ``False``: only channels a lookup shows are public.
    :param allow_direct_messages: Whether the caller's direct messages and group
        direct messages may be read, whichever channels are listed. Default ``False``.
    :param tool_prefixes: Server prefixes to strip. ``None`` uses the defaults.
    :param deny_reason: Reason text attached to DENY decisions.
    :returns: A one-argument policy callable.
    """
    channel_ids, channel_names = _split_channels(read_channels)
    config = _SlackConfig(
        channel_ids=channel_ids,
        channel_names=channel_names,
        allow_post=allow_post,
        allow_private=allow_private,
        allow_direct_messages=allow_direct_messages,
        deny_reason=deny_reason,
    )
    prefixes = tuple(tool_prefixes) if tool_prefixes is not None else _DEFAULT_TOOL_PREFIXES

    def _evaluate(event: PolicyEvent) -> PolicyResponse | None:
        """
        Route a Slack event: learn channel IDs from results, gate tool calls.

        :param event: The policy event.
        :returns: A :class:`PolicyResponse`, or ``None`` to abstain.
        """
        phase = event.get("type")
        if phase == "tool_result":
            result = _LookupResult(event.get("data"))
            channels = _record_looked_up_channels(event, prefixes, config, result)
            if not config.allow_direct_messages:
                return channels
            direct_messages = _record_direct_messages(event, prefixes, result)
            if channels is None or direct_messages is None:
                return channels or direct_messages
            updates = [*channels["state_updates"], *direct_messages["state_updates"]]
            return {"result": "ALLOW", "state_updates": updates}
        if phase == "tool_call":
            return _decide_tool_call(event, prefixes, config)
        return None

    return _evaluate


def is_slack_tool(tool_name: str) -> bool:
    """
    Whether a tool is one of the Slack MCP tools this module knows, bare or under
    a default server prefix.

    Narrower than what :func:`slack_policy` denies: the policy refuses every
    ``slack_*`` name it does not know, while this names only the known tools, so
    another server's ``slack_export__tool`` is not taken for a Slack tool.

    :param tool_name: Raw tool name, e.g. ``"mcp__slack__slack_read_api_call"``.
    :returns: ``True`` for the API-call tools, their batch forms and the reference tools.
    """
    canonical = canonical_tool_name(tool_name, _DEFAULT_TOOL_PREFIXES)
    return canonical in _SINGLE_CALL_TOOLS | _BATCH_CALL_TOOLS | _DOCUMENTATION_TOOLS


# The policy an automation gets by default: no channel is readable until its
# owner lists the ones the automation watches.
AUTOMATION_DEFAULT_NAME = "slack_watched_channels"

POLICY_REGISTRY: list[dict[str, Any]] = [  # type: ignore[explicit-any]
    {
        "handler": "omnigent.policies.builtins.slack.slack_policy",
        "kind": "factory",
        "name": "Slack Channel Access",
        "description": (
            "Limits reading Slack messages to listed public channels, through a Slack "
            "MCP server whose tools take a Web API method. Channel and people lookups "
            "stay allowed; search and every method not limited to one channel are "
            "denied. Posting is allowed unless turned off, and listed private channels "
            "and the caller's direct messages can be made readable."
        ),
        "params_schema": {
            "type": "object",
            "properties": {
                "read_channels": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": (
                        "Channels whose messages may be read, by ID or name. Empty allows none."
                    ),
                },
                "allow_post": {
                    "type": "boolean",
                    "description": "Allow posting, editing and reacting.",
                    "default": True,
                },
                "allow_private": {
                    "type": "boolean",
                    "description": (
                        "Allow reading listed private channels and direct messages. "
                        "When off, only public channels are readable."
                    ),
                    "default": False,
                },
                "allow_direct_messages": {
                    "type": "boolean",
                    "description": (
                        "Allow reading the caller's direct messages and group direct "
                        "messages, whichever channels are listed."
                    ),
                    "default": False,
                },
                "tool_prefixes": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Server prefixes to strip from tool names.",
                },
                "deny_reason": {
                    "type": "string",
                    "description": "Reason text attached to DENY decisions.",
                },
            },
        },
        "automation_default": {
            "name": AUTOMATION_DEFAULT_NAME,
            "factory_params": {"read_channels": []},
        },
    },
]
