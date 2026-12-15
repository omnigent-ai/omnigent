"""
Tests for the built-in Slack policy (:mod:`omnigent.policies.builtins.slack`).

- The decision table runs the callable directly: which API methods a session may
  call, through which tools, for which channels. It allows private channels, so a
  channel listed by ID is readable at once; the public-only default has its own case.
- The name-lookup journey runs a real :class:`PolicyEngine` over a SQLite store,
  because the looked-up channel ID has to survive an engine rebuild.
- The registry case covers discovery, schema validation and the automation default.
"""

from __future__ import annotations

import json
from typing import Any

import pytest

from omnigent.policies.builtins.slack import (
    AUTOMATION_DEFAULT_NAME,
    CHANNEL_NAME_IDS_STATE_KEY,
    MAX_CHANNEL_NAME_IDS,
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
    """A fresh engine over the Slack policy, as the server builds for each evaluation."""
    spec = FunctionPolicySpec(
        name="slack_guard",
        on=None,
        function=FunctionRef(path=_HANDLER, arguments={"read_channels": read_channels}),
    )
    return PolicyEngine(
        policies=[resolve_function_policy(spec)],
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
    assert state.get(CHANNEL_NAME_IDS_STATE_KEY) == [f"eng-support={_WATCHED}"]
    rebuilt = _engine(store, conversation.id, state, ["eng-support"])
    assert await _history(rebuilt, _WATCHED) == PolicyAction.ALLOW
    assert await _history(rebuilt, _OTHER) == PolicyAction.DENY

    # The owner lists another channel instead, or none: the learned ID is revoked.
    for replaced in (["finance-private"], []):
        assert await _history(_engine(store, conversation.id, state, replaced), _WATCHED) == (
            PolicyAction.DENY
        )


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

    assert learned(_READ, "conversations.info") == [f"eng-support={_WATCHED}"]
    assert learned(_READ, "users.conversations") == [f"eng-support={_WATCHED}"]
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
    assert learned(_READ, "conversations.info", state=stale) == [f"eng-support={_WATCHED}"]
    # A policy listing more names than the limit keeps the newest entries.
    names = [f"team-{n}" for n in range(MAX_CHANNEL_NAME_IDS)]
    crowded = slack_policy(read_channels=[*names, "eng-support"])
    listed = {
        CHANNEL_NAME_IDS_STATE_KEY: [f"{name}=C0TEAM{n:04d}" for n, name in enumerate(names)]
    }
    event = tool_result_event(_READ, channel, listed, {"endpoint": "conversations.info"})
    kept = (crowded(event) or {})["state_updates"][0]["value"]
    assert len(kept) == MAX_CHANNEL_NAME_IDS
    assert kept[0] == "team-1=C0TEAM0001" and kept[-1] == f"eng-support={_WATCHED}"
    # Learning the same ID again writes nothing.
    known = {CHANNEL_NAME_IDS_STATE_KEY: [f"eng-support={_WATCHED}"]}
    assert learned(_READ, "conversations.info", state=known) is None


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
    assert state == {CHANNEL_NAME_IDS_STATE_KEY: [f"eng-support={_WATCHED}"]}
    assert verdict(_WATCHED, state, allow_private=False) == "abstain"
    for unread in (_PRIVATE, _DIRECT_MESSAGE, _OTHER):
        assert verdict(unread, state, allow_private=False) == "DENY"
    # The owner can make the listed private channel and direct message readable.
    assert verdict(_PRIVATE, {}) == "abstain"
    assert verdict(_DIRECT_MESSAGE, {}) == "abstain"

    # A channel that turned private since it was looked up stops being readable.
    converted = after_lookup([{"id": _WATCHED, "name": "eng-support", "is_private": True}], state)
    assert converted == {CHANNEL_NAME_IDS_STATE_KEY: []}
    assert verdict(_WATCHED, converted, allow_private=False) == "DENY"


def test_the_registry_offers_the_policy_and_its_automation_default() -> None:
    load_registry()
    entry = get_entry(_HANDLER)

    assert entry is not None and entry.kind == "factory"
    assert entry.automation_default == {
        "name": AUTOMATION_DEFAULT_NAME,
        "factory_params": {"read_channels": []},
    }
    assert (
        validate_factory_params(
            _HANDLER, {"read_channels": ["eng"], "allow_post": False, "allow_private": True}
        )
        is None
    )
    assert validate_factory_params(_HANDLER, {"read_channels": "eng"}) is not None
