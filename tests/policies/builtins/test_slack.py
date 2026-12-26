"""
Tests for the built-in Slack policy (:mod:`omnigent.policies.builtins.slack`).

- The decision table runs the callable directly: which API methods a session may
  call, through which tools, for which channels. It allows private channels, so a
  channel listed by ID is readable at once; the public-only default has its own case.
- The name-lookup journey runs a real :class:`PolicyEngine` over a SQLite store,
  because the looked-up channel ID has to survive an engine rebuild.
- The two-policy journey also runs a real engine: both policies write the same
  state key, and the one that reads only public channels must not trust the other.
- The direct-message cases run the callable directly: which conversations
  ``allow_direct_messages`` opens, and what a lookup result teaches. Their journey
  runs a real engine, because a learned group direct message has to survive a rebuild.
- The registry case covers discovery and schema validation.
"""

from __future__ import annotations

import json
from typing import Any

import pytest

from omnigent.policies.builtins.slack import (
    CHANNEL_NAME_IDS_STATE_KEY,
    DIRECT_MESSAGE_IDS_STATE_KEY,
    MAX_CHANNEL_NAME_IDS,
    MAX_DIRECT_MESSAGE_IDS,
    MAX_DIRECT_MESSAGE_LOOKUP_CHARS,
    slack_policy,
)
from omnigent.policies.function import resolve_function_policy
from omnigent.policies.registry import get_entry, load_registry, validate_factory_params
from omnigent.policies.types import EvaluationContext
from omnigent.runtime.policies.engine import PolicyEngine
from omnigent.spec.types import FunctionPolicySpec, FunctionRef, Phase, PolicyAction
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from tests.policies.builtins.helpers import tool_call_event, tool_result_event

_HANDLER = "omnigent.policies.builtins.slack.slack_policy"
_READ = "mcp__slack__slack_read_api_call"
_WRITE = "mcp__slack__slack_write_api_call"
_BATCH_READ = "mcp__slack__slack_batch_read_api_call"
_WATCHED = "C0WATCHED01"
_OTHER = "C0OTHER0001"
_DIRECT_MESSAGE = "D0DIRECT001"
_PRIVATE = "C0PRIVATE01"
_GROUP_DIRECT_MESSAGE = "C0GROUPDM01"


def _decision(
    tool: str,
    arguments: dict[str, Any],
    *,
    session_state: dict[str, Any] | None = None,
    **policy_arguments: Any,
) -> str:
    """The policy's verdict on one tool call: ``"DENY"``, or ``"abstain"`` when it allows."""
    policy = slack_policy(
        **({"read_channels": [_WATCHED], "allow_private": True} | policy_arguments)
    )
    response = policy(tool_call_event(tool, arguments, session_state))
    return "abstain" if response is None else response["result"]


@pytest.mark.parametrize(
    ("tool", "arguments", "expected"),
    [
        pytest.param(
            _READ,
            {"endpoint": "conversations.history", "params": {"channel": _WATCHED}},
            "abstain",
            id="history-of-a-listed-channel",
        ),
        pytest.param(
            "slack__slack_read_api_call",
            {"endpoint": "conversations.replies", "params": {"channel": _WATCHED, "ts": "1.2"}},
            "abstain",
            id="thread-of-a-listed-channel-on-another-server-prefix",
        ),
        pytest.param(
            _READ,
            {"endpoint": "conversations.history", "params": {"channel": _OTHER}},
            "DENY",
            id="history-of-another-channel",
        ),
        pytest.param(
            _READ,
            {"endpoint": "conversations.history", "params": {"channel": _DIRECT_MESSAGE}},
            "DENY",
            id="history-of-a-direct-message",
        ),
        pytest.param(
            _READ, {"endpoint": "conversations.history"}, "DENY", id="history-without-a-channel"
        ),
        pytest.param(
            _READ,
            {"endpoint": "search.messages", "params": {"query": "secret", "channel": _WATCHED}},
            "DENY",
            id="search-even-when-it-names-a-listed-channel",
        ),
        pytest.param(
            _WRITE,
            {"endpoint": "conversations.history", "params": {"channel": _OTHER}},
            "DENY",
            id="a-read-sent-through-the-write-tool",
        ),
        pytest.param(_READ, {"params": {"channel": _WATCHED}}, "DENY", id="no-method"),
        pytest.param(
            _READ,
            {"endpoint": "conversations.list", "params": {"types": "private_channel,im"}},
            "abstain",
            id="listing-channels",
        ),
        pytest.param(
            _READ, {"endpoint": "users.info", "params": {"user": "U1"}}, "abstain", id="a-person"
        ),
        pytest.param(
            _WRITE,
            {"endpoint": "chat.postMessage", "params": {"channel": _OTHER, "text": "hi"}},
            "abstain",
            id="posting-to-any-channel",
        ),
        pytest.param(
            _BATCH_READ,
            {"endpoint": "conversations.history", "batch_params": [{"channel": _WATCHED}]},
            "abstain",
            id="a-batch-of-listed-channels",
        ),
        pytest.param(
            _BATCH_READ,
            {
                "endpoint": "conversations.history",
                "batch_params": [{"channel": _WATCHED}, {"channel": _OTHER}],
            },
            "DENY",
            id="a-batch-with-one-other-channel",
        ),
        pytest.param(
            _BATCH_READ, {"endpoint": "conversations.history"}, "DENY", id="a-batch-of-nothing"
        ),
        pytest.param("mcp__slack__slack_get_api_info", {}, "abstain", id="the-api-reference"),
        pytest.param("mcp__slack__slack_export", {}, "DENY", id="an-unknown-slack-tool"),
        pytest.param(
            "mcp__google__gmail_search", {"query": "x"}, "abstain", id="another-service's-tool"
        ),
    ],
)
def test_reads_stay_in_the_listed_channels(
    tool: str, arguments: dict[str, Any], expected: str
) -> None:
    assert _decision(tool, arguments) == expected


def test_posting_can_be_turned_off_and_no_listed_channel_reads_nothing() -> None:
    post = {"endpoint": "chat.postMessage", "params": {"channel": _WATCHED, "text": "hi"}}
    history = {"endpoint": "conversations.history", "params": {"channel": _WATCHED}}

    assert _decision(_WRITE, post, allow_post=False) == "DENY"
    # The automation default: nothing is readable until a channel is listed.
    assert _decision(_READ, history, read_channels=[]) == "DENY"
    assert _decision(_READ, history, read_channels=None) == "DENY"
    # A custom server name is matched through tool_prefixes.
    assert _decision("chat__slack_read_api_call", history, tool_prefixes=["chat__"]) == "abstain"
    assert _decision("chat__slack_read_api_call", {"endpoint": "search.all"}) == "abstain"


def _engine(
    store: SqlAlchemyConversationStore,
    conversation_id: str,
    state: dict[str, Any],
    read_channels: list[str],
) -> PolicyEngine:
    """A fresh engine over one Slack policy, as the server builds for each evaluation."""
    return _engine_of(store, conversation_id, state, [{"read_channels": read_channels}])


def _engine_of(
    store: SqlAlchemyConversationStore,
    conversation_id: str,
    state: dict[str, Any],
    policies: list[dict[str, Any]],
) -> PolicyEngine:
    """A fresh engine over Slack policies with the given arguments, in that order."""
    specs = [
        FunctionPolicySpec(
            name=f"slack_guard_{index}",
            on=None,
            function=FunctionRef(path=_HANDLER, arguments=arguments),
        )
        for index, arguments in enumerate(policies)
    ]
    return PolicyEngine(
        policies=[resolve_function_policy(spec) for spec in specs],
        label_defs={},
        ask_timeout=30,
        conversation_id=conversation_id,
        initial_labels={},
        initial_session_state=state,
        conversation_store=store,
    )


async def _history(engine: PolicyEngine, channel: str) -> PolicyAction:
    arguments = {"endpoint": "conversations.history", "params": {"channel": channel}}
    result = await engine.evaluate(
        EvaluationContext(
            phase=Phase.TOOL_CALL, tool_name=_READ, content={"name": _READ, "arguments": arguments}
        )
    )
    return result.action


async def test_a_channel_listed_by_name_is_readable_once_a_lookup_shows_its_id(
    db_uri: str,
) -> None:
    store = SqlAlchemyConversationStore(db_uri)
    conversation = store.create_conversation()
    engine = _engine(store, conversation.id, {}, ["#Eng-Support"])
    assert await _history(engine, _WATCHED) == PolicyAction.DENY

    # The listing names the watched channel and one that is not listed.
    listing = {
        "ok": True,
        "channels": [
            {"id": _WATCHED, "name": "eng-support", "is_private": False},
            {"id": _OTHER, "name": "finance-private", "is_private": True},
        ],
    }
    # The lookup a Slack channel trigger's prompt asks for.
    lookup = {"endpoint": "users.conversations", "params": {"types": "public_channel"}}
    recorded = await engine.evaluate(
        EvaluationContext(
            phase=Phase.TOOL_RESULT,
            tool_name=_READ,
            content={"result": json.dumps(listing)},
            request_data={"name": _READ, "arguments": lookup},
        )
    )
    assert recorded.action == PolicyAction.ALLOW

    reloaded = store.get_conversation(conversation.id)
    assert reloaded is not None
    state = dict(reloaded.session_state)
    assert state.get(CHANNEL_NAME_IDS_STATE_KEY) == [f"eng-support={_WATCHED}=public"]
    rebuilt = _engine(store, conversation.id, state, ["eng-support"])
    assert await _history(rebuilt, _WATCHED) == PolicyAction.ALLOW
    assert await _history(rebuilt, _OTHER) == PolicyAction.DENY

    # The owner lists another channel instead, or none: the learned ID is revoked.
    for replaced in (["finance-private"], []):
        assert await _history(_engine(store, conversation.id, state, replaced), _WATCHED) == (
            PolicyAction.DENY
        )

    # The channel is renamed, so the listed name no longer means that ID: a lookup
    # showing the ID under its new name ends the read, public or private.
    for renamed_private in (False, True):
        store.set_session_state(conversation.id, state)
        renamed = {"id": _WATCHED, "name": "restricted", "is_private": renamed_private}
        again = await _engine(store, conversation.id, state, ["eng-support"]).evaluate(
            EvaluationContext(
                phase=Phase.TOOL_RESULT,
                tool_name=_READ,
                content={"result": json.dumps({"ok": True, "channel": renamed})},
                request_data={"name": _READ, "arguments": {"endpoint": "conversations.info"}},
            )
        )
        assert again.action == PolicyAction.ALLOW
        after = store.get_conversation(conversation.id)
        assert after is not None
        assert dict(after.session_state).get(CHANNEL_NAME_IDS_STATE_KEY) == []
        rebuilt = _engine(store, conversation.id, dict(after.session_state), ["eng-support"])
        assert await _history(rebuilt, _WATCHED) == PolicyAction.DENY


def test_only_a_lookup_result_teaches_a_channel_id() -> None:
    policy = slack_policy(read_channels=["eng-support"])
    channel = json.dumps(
        {"ok": True, "channel": {"id": _WATCHED, "name": "eng-support", "is_private": False}}
    )

    def learned(
        tool: str, method: str, result: str = channel, state: dict[str, Any] | None = None
    ) -> list[str] | None:
        """The name-ID entries the session keeps after the result, or None when unchanged."""
        event = tool_result_event(tool, result, state, {"endpoint": method})
        updates = (policy(event) or {}).get("state_updates", [])
        return updates[0]["value"] if updates else None

    assert learned(_READ, "conversations.info") == [f"eng-support={_WATCHED}=public"]
    assert learned(_READ, "users.conversations") == [f"eng-support={_WATCHED}=public"]
    # A batch nests each call's result, as an object or as the text the tool returned.
    batch = json.dumps({"results": [{"result": channel}, {"result": json.loads(channel)}]})
    assert learned(_BATCH_READ, "conversations.info", batch) == [f"eng-support={_WATCHED}=public"]
    assert learned(_BATCH_READ, "conversations.info", json.dumps({"result": channel})) == [
        f"eng-support={_WATCHED}=public"
    ]
    assert learned(_BATCH_READ, "conversations.info", json.dumps([json.loads(channel)])) == [
        f"eng-support={_WATCHED}=public"
    ]
    # A message that quotes a channel object is not a lookup.
    assert learned(_READ, "conversations.history") is None
    assert learned("mcp__other__search", "conversations.info") is None
    assert learned(_READ, "conversations.info", "not json") is None
    # A channel whose name is not listed stays unreadable.
    other = json.dumps({"channel": {"id": _OTHER, "name": "finance-private", "is_private": False}})
    assert learned(_READ, "conversations.info", other) is None
    # Entries for names the policy no longer lists are dropped when it next learns one.
    stale = {
        CHANNEL_NAME_IDS_STATE_KEY: [f"old-{n}=C0OLD{n:05d}" for n in range(MAX_CHANNEL_NAME_IDS)]
    }
    assert learned(_READ, "conversations.info", state=stale) == [f"eng-support={_WATCHED}=public"]
    # A policy listing more names than the limit keeps the newest entries.
    names = [f"team-{n}" for n in range(MAX_CHANNEL_NAME_IDS)]
    crowded = slack_policy(read_channels=[*names, "eng-support"])
    listed = {
        CHANNEL_NAME_IDS_STATE_KEY: [
            f"{name}=C0TEAM{n:04d}=public" for n, name in enumerate(names)
        ]
    }
    event = tool_result_event(_READ, channel, listed, {"endpoint": "conversations.info"})
    kept = (crowded(event) or {})["state_updates"][0]["value"]
    assert len(kept) == MAX_CHANNEL_NAME_IDS
    assert kept[0] == "team-1=C0TEAM0001=public"
    assert kept[-1] == f"eng-support={_WATCHED}=public"
    # Learning the same channel again writes nothing, wherever its entry sits.
    known = {
        CHANNEL_NAME_IDS_STATE_KEY: [f"eng-support={_WATCHED}=public", "team-1=C0TEAM0001=public"]
    }
    assert (
        crowded(tool_result_event(_READ, channel, known, {"endpoint": "conversations.info"}))
        is None
    )


def test_only_channels_a_lookup_shows_are_public_are_readable_by_default() -> None:
    listed = [_WATCHED, _PRIVATE, _DIRECT_MESSAGE, "secret-plans"]
    policy = slack_policy(read_channels=listed)

    def verdict(channel: str, state: dict[str, Any], **arguments: Any) -> str:
        """The verdict on reading one channel's history with the given session state."""
        call = {"endpoint": "conversations.history", "params": {"channel": channel}}
        return _decision(_READ, call, session_state=state, read_channels=listed, **arguments)

    def after_lookup(channels: list[dict[str, Any]], state: dict[str, Any]) -> dict[str, Any]:
        """The session state once a channel listing returned ``channels``."""
        result = json.dumps({"ok": True, "channels": channels})
        event = tool_result_event(_READ, result, state, {"endpoint": "users.conversations"})
        updates = (policy(event) or {}).get("state_updates", [])
        return {**state, **{update["key"]: update["value"] for update in updates}}

    # A channel listed by ID is not readable before a lookup shows what it is.
    assert verdict(_WATCHED, {}, allow_private=False) == "DENY"
    state = after_lookup(
        [
            {"id": _WATCHED, "name": "eng-support", "is_private": False},
            {"id": _PRIVATE, "name": "secret-plans", "is_private": True},
            {"id": _DIRECT_MESSAGE, "is_im": True, "is_private": True},
            # Slack marks a group direct message as a channel, so the ID alone can't tell.
            {"id": "C0GROUPDM01", "name": "mpdm-a--b-1", "is_private": True, "is_mpim": True},
            # A result that does not say whether a channel is private teaches nothing.
            {"id": _OTHER, "name": "secret-plans"},
        ],
        {},
    )
    # Each listed channel is kept with what the result said; only one says public.
    assert state == {
        CHANNEL_NAME_IDS_STATE_KEY: [
            f"={_DIRECT_MESSAGE}=other",
            f"eng-support={_WATCHED}=public",
            f"secret-plans={_OTHER}=other",
            f"secret-plans={_PRIVATE}=other",
        ]
    }
    assert verdict(_WATCHED, state, allow_private=False) == "abstain"
    for unread in (_PRIVATE, _DIRECT_MESSAGE, _OTHER):
        assert verdict(unread, state, allow_private=False) == "DENY"
    # The owner can make the listed private channel and direct message readable.
    assert verdict(_PRIVATE, {}) == "abstain"
    assert verdict(_DIRECT_MESSAGE, {}) == "abstain"

    # A channel that turned private since it was looked up stops being readable.
    converted = after_lookup([{"id": _WATCHED, "name": "eng-support", "is_private": True}], state)
    assert converted[CHANNEL_NAME_IDS_STATE_KEY][1] == f"eng-support={_WATCHED}=other"
    assert verdict(_WATCHED, converted, allow_private=False) == "DENY"
    # An entry that does not say what the lookup found is not taken for public.
    unmarked = {CHANNEL_NAME_IDS_STATE_KEY: [f"eng-support={_WATCHED}"]}
    assert verdict(_WATCHED, unmarked, allow_private=False) == "DENY"


@pytest.mark.parametrize("public_only_first", [True, False])
@pytest.mark.parametrize("listed_as", ["secret-plans", _PRIVATE])
async def test_a_public_only_policy_does_not_trust_what_a_permissive_one_learned(
    db_uri: str, public_only_first: bool, listed_as: str
) -> None:
    store = SqlAlchemyConversationStore(db_uri)
    conversation = store.create_conversation()
    public_only = {"read_channels": [listed_as, "eng-support"]}
    permissive = {"read_channels": ["secret-plans", "eng-support"], "allow_private": True}
    policies = [public_only, permissive] if public_only_first else [permissive, public_only]

    def engine(state: dict[str, Any]) -> PolicyEngine:
        return _engine_of(store, conversation.id, state, policies)

    listing = {
        "ok": True,
        "channels": [
            {"id": _WATCHED, "name": "eng-support", "is_private": False},
            {"id": _PRIVATE, "name": "secret-plans", "is_private": True},
        ],
    }
    lookup = {"endpoint": "users.conversations", "params": {"types": "private_channel"}}
    recorded = await engine({}).evaluate(
        EvaluationContext(
            phase=Phase.TOOL_RESULT,
            tool_name=_READ,
            content={"result": json.dumps(listing)},
            request_data={"name": _READ, "arguments": lookup},
        )
    )
    assert recorded.action == PolicyAction.ALLOW

    reloaded = store.get_conversation(conversation.id)
    assert reloaded is not None
    rebuilt = engine(dict(reloaded.session_state))
    # Both policies list the private channel and one of them may read it; the session may not.
    assert await _history(rebuilt, _PRIVATE) == PolicyAction.DENY
    # The channel both list and the lookup showed public stays readable.
    assert await _history(rebuilt, _WATCHED) == PolicyAction.ALLOW


def test_direct_messages_are_readable_only_when_allowed() -> None:
    def history(channel: str) -> dict[str, Any]:
        return {"endpoint": "conversations.history", "params": {"channel": channel}}

    shown = {DIRECT_MESSAGE_IDS_STATE_KEY: [_GROUP_DIRECT_MESSAGE]}
    # What a direct-message automation gets: no channel, direct messages only.
    direct_only = {"read_channels": [], "allow_private": False, "allow_direct_messages": True}

    assert _decision(_READ, history(_DIRECT_MESSAGE), **direct_only) == "abstain"
    assert _decision(_READ, history(_GROUP_DIRECT_MESSAGE), **direct_only) == "DENY"
    assert (
        _decision(_READ, history(_GROUP_DIRECT_MESSAGE), session_state=shown, **direct_only)
        == "abstain"
    )
    # Channels, public or private, and search stay closed.
    assert _decision(_READ, history(_WATCHED), **direct_only) == "DENY"
    assert _decision(_READ, history(_PRIVATE), session_state=shown, **direct_only) == "DENY"
    assert _decision(_READ, {"endpoint": "search.messages"}, **direct_only) == "DENY"
    # Without the option the same reads are refused, whatever another policy recorded.
    closed = {"read_channels": [], "allow_private": False}
    assert _decision(_READ, history(_DIRECT_MESSAGE), **closed) == "DENY"
    assert (
        _decision(_READ, history(_GROUP_DIRECT_MESSAGE), session_state=shown, **closed) == "DENY"
    )
    # It adds to the listed channels; it does not replace them.
    assert _decision(_READ, history(_WATCHED), allow_direct_messages=True) == "abstain"
    assert _decision(_READ, history(_DIRECT_MESSAGE), allow_direct_messages=True) == "abstain"


def test_only_a_lookup_result_teaches_a_group_direct_message() -> None:
    policy = slack_policy(read_channels=[], allow_direct_messages=True)
    group = json.dumps({"ok": True, "channel": {"id": _GROUP_DIRECT_MESSAGE, "is_mpim": True}})

    def learned(
        tool: str, method: str, result: str = group, state: dict[str, Any] | None = None
    ) -> list[str] | None:
        """The group direct-message IDs kept after the result, or None when unchanged."""
        event = tool_result_event(tool, result, state, {"endpoint": method})
        updates = (policy(event) or {}).get("state_updates", [])
        assert all(update["key"] == DIRECT_MESSAGE_IDS_STATE_KEY for update in updates)
        return updates[0]["value"] if updates else None

    assert learned(_READ, "conversations.info") == [_GROUP_DIRECT_MESSAGE]
    assert learned(_WRITE, "conversations.open") == [_GROUP_DIRECT_MESSAGE]
    listed = json.dumps(
        {"channels": [{"id": _GROUP_DIRECT_MESSAGE, "is_mpim": True}, {"id": _WATCHED}]}
    )
    assert learned(_READ, "users.conversations", listed) == [_GROUP_DIRECT_MESSAGE]
    # A message that quotes a conversation object is not a lookup, and neither is another tool's.
    assert learned(_READ, "conversations.history") is None
    assert learned("mcp__other__search", "conversations.info") is None
    # A channel, or a result that does not say, teaches nothing.
    channel = json.dumps({"channel": {"id": _PRIVATE, "is_private": True, "is_mpim": False}})
    assert learned(_READ, "conversations.info", channel) is None
    unsaid = json.dumps({"channel": {"id": _GROUP_DIRECT_MESSAGE}})
    assert learned(_READ, "conversations.info", unsaid) is None
    # A later result showing the ID is something else forgets it.
    known = {DIRECT_MESSAGE_IDS_STATE_KEY: [_GROUP_DIRECT_MESSAGE]}
    assert learned(_READ, "conversations.info", unsaid, known) == []
    assert learned(_READ, "conversations.info", state=known) is None
    # The newest IDs are kept.
    crowded = {
        DIRECT_MESSAGE_IDS_STATE_KEY: [f"C0GROUP{n:04d}" for n in range(MAX_DIRECT_MESSAGE_IDS)]
    }
    kept = learned(_READ, "conversations.info", state=crowded)
    assert kept is not None and len(kept) == MAX_DIRECT_MESSAGE_IDS
    assert kept[0] == "C0GROUP0001" and kept[-1] == _GROUP_DIRECT_MESSAGE
    # A policy that does not allow direct messages records none.
    channels_only = slack_policy(read_channels=["eng-support"])
    event = tool_result_event(_READ, group, None, {"endpoint": "conversations.info"})
    assert channels_only(event) is None
    # A result too long to decode for this teaches nothing; one just under the limit does.
    padding = MAX_DIRECT_MESSAGE_LOOKUP_CHARS - len(group) - len('{"pad": "", "result": }')
    fits = json.dumps({"pad": "x" * padding, "result": json.loads(group)})
    assert len(fits) == MAX_DIRECT_MESSAGE_LOOKUP_CHARS
    assert learned(_READ, "conversations.list", fits) == [_GROUP_DIRECT_MESSAGE]
    too_long = json.dumps({"pad": "x" * (padding + 1), "result": json.loads(group)})
    assert learned(_READ, "conversations.list", too_long) is None
    # The limit holds when a channel listed by name has the same result decoded anyway.
    both = slack_policy(read_channels=["eng-support"], allow_direct_messages=True)
    listing = [
        {"id": _WATCHED, "name": "eng-support", "is_private": False},
        {"id": _GROUP_DIRECT_MESSAGE, "is_mpim": True},
    ]
    long_listing = json.dumps({"pad": "x" * MAX_DIRECT_MESSAGE_LOOKUP_CHARS, "channels": listing})
    event = tool_result_event(_READ, long_listing, None, {"endpoint": "users.conversations"})
    assert (both(event) or {}).get("state_updates") == [
        {
            "key": CHANNEL_NAME_IDS_STATE_KEY,
            "action": "set",
            "value": [f"eng-support={_WATCHED}=public"],
        }
    ]


async def test_a_group_direct_message_stays_readable_until_a_lookup_says_otherwise(
    db_uri: str,
) -> None:
    store = SqlAlchemyConversationStore(db_uri)
    conversation = store.create_conversation()
    # One policy that reads a channel listed by name and the caller's direct messages.
    arguments = [{"read_channels": ["eng-support"], "allow_direct_messages": True}]

    async def looked_up(state: dict[str, Any], channels: list[dict[str, Any]]) -> dict[str, Any]:
        """Evaluate a listing result on a fresh engine and return the stored state."""
        recorded = await _engine_of(store, conversation.id, state, arguments).evaluate(
            EvaluationContext(
                phase=Phase.TOOL_RESULT,
                tool_name=_READ,
                content={"result": json.dumps({"ok": True, "channels": channels})},
                request_data={"name": _READ, "arguments": {"endpoint": "users.conversations"}},
            )
        )
        assert recorded.action == PolicyAction.ALLOW
        reloaded = store.get_conversation(conversation.id)
        assert reloaded is not None
        return dict(reloaded.session_state)

    fresh = _engine_of(store, conversation.id, {}, arguments)
    assert await _history(fresh, _GROUP_DIRECT_MESSAGE) == PolicyAction.DENY
    assert await _history(fresh, _DIRECT_MESSAGE) == PolicyAction.ALLOW

    # One result teaches both kinds of state: the listed channel and the group direct message.
    state = await looked_up(
        {},
        [
            {"id": _WATCHED, "name": "eng-support", "is_private": False},
            {"id": _GROUP_DIRECT_MESSAGE, "is_mpim": True, "is_private": True},
        ],
    )
    assert state.get(CHANNEL_NAME_IDS_STATE_KEY) == [f"eng-support={_WATCHED}=public"]
    assert state.get(DIRECT_MESSAGE_IDS_STATE_KEY) == [_GROUP_DIRECT_MESSAGE]
    rebuilt = _engine_of(store, conversation.id, state, arguments)
    assert await _history(rebuilt, _GROUP_DIRECT_MESSAGE) == PolicyAction.ALLOW
    assert await _history(rebuilt, _WATCHED) == PolicyAction.ALLOW
    assert await _history(rebuilt, _PRIVATE) == PolicyAction.DENY

    # A later result shows the ID is a private channel now: it stops being readable.
    state = await looked_up(state, [{"id": _GROUP_DIRECT_MESSAGE, "is_private": True}])
    assert state.get(DIRECT_MESSAGE_IDS_STATE_KEY) == []
    rebuilt = _engine_of(store, conversation.id, state, arguments)
    assert await _history(rebuilt, _GROUP_DIRECT_MESSAGE) == PolicyAction.DENY
    assert await _history(rebuilt, _WATCHED) == PolicyAction.ALLOW


def test_the_registry_offers_the_policy() -> None:
    load_registry()
    entry = get_entry(_HANDLER)

    assert entry is not None and entry.kind == "factory"
    accepted = {
        "read_channels": ["eng"],
        "allow_post": False,
        "allow_private": True,
        "allow_direct_messages": True,
    }
    assert validate_factory_params(_HANDLER, accepted) is None
    assert validate_factory_params(_HANDLER, {"read_channels": "eng"}) is not None
