"""Built-in tools that write to and read the session owner's Inbox.

Registered unless the agent spec sets ``tool_groups.user_inbox: false``, and
kept by the runner only when the server offers the Inbox to the session's
owner. The runner forwards them to the server's ``/v1/inbox/items`` endpoints.
Not to be confused with ``sys_read_inbox``, which drains an agent's own
queue of background-work results.

``sys_user_inbox_post``
    Post one suggestion to the owner's Inbox.

``sys_user_inbox_ask``
    Ask questions that wait there; the answer arrives as the session's next message.
    Offered only when the server enables the ``inbox_decisions`` feature.

``sys_user_inbox_list``
    List the agent's recent suggestions with the owner's responses.

``sys_user_inbox_withdraw``
    Take back an open item this session posted.
"""

from __future__ import annotations

from typing import Any

from omnigent.entities.workflow_questions import OPTIONS_MAX, OPTIONS_MIN, QUESTIONS_MAX
from omnigent.tools.base import Tool

# How far back sys_user_inbox_list reads, so the agent sees what it already posted.
USER_INBOX_LIST_WINDOW_DAYS = 30


class SysUserInboxPostTool(Tool):
    """Post a suggestion to the owner's Inbox. Dispatched to ``POST /v1/inbox/items``."""

    @classmethod
    def name(cls) -> str:
        """:returns: ``"sys_user_inbox_post"``."""
        return "sys_user_inbox_post"

    @classmethod
    def description(cls) -> str:
        """:returns: Human-readable description of the tool."""
        return (
            "Post one item to the user's Inbox, which they read after this conversation: a "
            "follow-up, a piece of information, or a reminder. Unless your instructions say "
            "otherwise, post only when the user asked you to remind or notify them later, or "
            "when you find something they must act on after this session ends and would "
            "otherwise miss. Do not post to report progress or a finished task, to repeat what "
            "you already said here, or to ask a question you can ask in this conversation. "
            "Call sys_user_inbox_list first and skip anything the user already has. Reuse an "
            "existing item's topic when posting about the same thing. If the server reports "
            "duplicate: true, the item already exists; do not post it again. To change your "
            "open item, withdraw it with sys_user_inbox_withdraw and post the new version."
        )

    def get_schema(self) -> dict[str, Any]:
        """:returns: The OpenAI-format tool schema."""
        return {
            "type": "function",
            "function": {
                "name": self.name(),
                "description": self.description(),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "kind": {
                            "type": "string",
                            "enum": ["followup", "info", "reminder"],
                            "description": "What the item is.",
                        },
                        "title": {
                            "type": "string",
                            "description": "One-line summary, under 200 characters.",
                        },
                        "body_md": {
                            "type": "string",
                            "description": "Markdown body: what and why, under 8000 characters.",
                        },
                        "links": {
                            "type": "array",
                            "description": (
                                "Evidence. Put the thing the item is about first, e.g. the "
                                "pull request or session."
                            ),
                            "items": {
                                "type": "object",
                                "properties": {
                                    "type": {"type": "string", "enum": ["session", "pr", "url"]},
                                    "ref": {
                                        "type": "string",
                                        "description": ("Session id, or a full http(s) URL."),
                                    },
                                    "label": {"type": "string"},
                                },
                                "required": ["type", "ref"],
                                "additionalProperties": False,
                            },
                        },
                        "topic": {
                            "type": "string",
                            "description": (
                                "Short slug naming what the item is about, e.g. "
                                "'rampup-flag'. Together with kind and the first link it "
                                "identifies the item, so reuse it for the same subject."
                            ),
                        },
                        "actions": {
                            "type": "array",
                            "description": (
                                "Up to three buttons. By default each opens a new session "
                                "prefilled with its prompt for the user to edit and send, "
                                "e.g. a reply to draft or a change to make. Set target to "
                                "'source_session' to make the button reply to this session "
                                "instead. Put the answer you recommend first: the card highlights "
                                "the first button."
                            ),
                            "items": {
                                "type": "object",
                                "properties": {
                                    "label": {
                                        "type": "string",
                                        "description": "Button text, under 60 characters.",
                                    },
                                    "prompt": {
                                        "type": "string",
                                        "description": (
                                            "Prompt the new session starts with, or, for "
                                            "target 'source_session', the message sent to "
                                            "this session."
                                        ),
                                    },
                                    "target": {
                                        "type": "string",
                                        "enum": ["source_session", "new_session"],
                                        "description": (
                                            "Where the prompt goes; default 'new_session'. "
                                            "Use 'source_session' when the button answers "
                                            "something you asked or tells this session to "
                                            "go on. The prompt is sent as is, as the user's "
                                            "own message to this session, with no editing, "
                                            "and the card shows it before the click, so "
                                            "write it as the user's reply; shell (!) and slash "
                                            "(/) commands are refused. Use "
                                            "'new_session' for separate work."
                                        ),
                                    },
                                },
                                "required": ["label", "prompt"],
                                "additionalProperties": False,
                            },
                        },
                        "media": {
                            "type": "array",
                            "description": (
                                "Optional rich content drawn on the card, at most three "
                                "blocks; add one only when it shows the point of the item. "
                                "The one block type is a chart: {type: 'chart', chart: "
                                "{version: 1, type: 'line' | 'bar', title, unit?, x: "
                                "[labels, at most 60], series: [{name, values: [number or "
                                "null, one per x label], emphasis?}] (at most 4), "
                                "highlight?: {from, to} (x labels), markers?: [{x, label}] "
                                "(at most 3), source?: {label, href?}}}. Use only numbers "
                                "from queries you ran, and state the key numbers in body_md "
                                "too."
                            ),
                            "items": {"type": "object"},
                        },
                        "expires_at": {
                            "type": "integer",
                            "description": (
                                "Optional Unix time after which the same item may be posted "
                                "again, for reminders tied to a date."
                            ),
                        },
                    },
                    "required": ["kind", "title", "body_md", "topic"],
                    "additionalProperties": False,
                },
            },
        }


class SysUserInboxAskTool(Tool):
    """Ask questions that wait in the owner's Inbox. Dispatched to ``POST /v1/inbox/items``."""

    @classmethod
    def name(cls) -> str:
        """:returns: ``"sys_user_inbox_ask"``."""
        return "sys_user_inbox_ask"

    @classmethod
    def description(cls) -> str:
        """:returns: Human-readable description of the tool."""
        return (
            "Ask the user to decide something without waiting for them. The questions stay in "
            "their Inbox, with your options as buttons or in their own words, until they "
            "answer, even if this session's host sleeps or restarts. The answer arrives here "
            "as a new message. Use it when the user may be away and the choice is theirs, or "
            "for a step only they can take, such as signing in (offer 'Done' and 'I can't'). If "
            "they are here and you can't go on without them, ask in the conversation instead. "
            "Don't ask what you can look up, or where one choice is safe to undo: take it and "
            "say so. They will not have this session open, so say what you are doing, what "
            "each option leads to and which you recommend. Ask everything about one subject in "
            "one call. Then finish what doesn't depend on the answer and end your turn; don't "
            "poll. Withdraw the item with sys_user_inbox_withdraw once you no longer need it. "
            "duplicate: true means you already asked exactly this; the reply says how it stands "
            "and when it was closed. If an old answer may no longer hold, ask again and say in "
            "context_md what has changed."
        )

    def get_schema(self) -> dict[str, Any]:
        """:returns: The OpenAI-format tool schema."""
        post = SysUserInboxPostTool().get_schema()["function"]["parameters"]["properties"]
        option = {
            "type": "object",
            "properties": {
                "label": {"type": "string", "description": "Button text, a few words."},
                "description": {
                    "type": "string",
                    "description": "What choosing it leads to, in a sentence.",
                },
            },
            "required": ["label"],
            "additionalProperties": False,
        }
        question = {
            "type": "object",
            "properties": {
                "question": {"type": "string"},
                "header": {"type": "string", "description": "Its subject in one or two words."},
                "options": {
                    "type": "array",
                    "items": option,
                    "minItems": OPTIONS_MIN,
                    "maxItems": OPTIONS_MAX,
                },
                "recommended": {
                    "type": "string",
                    "description": "The label of the option you would choose.",
                },
            },
            "required": ["question", "header", "options"],
            "additionalProperties": False,
        }
        return {
            "type": "function",
            "function": {
                "name": self.name(),
                "description": self.description(),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "title": {
                            "type": "string",
                            "description": "What is to be decided, in under 100 characters.",
                        },
                        "context_md": {
                            "type": "string",
                            "description": (
                                "Markdown: what the user needs to know to answer without "
                                "opening this session, under 8000 characters."
                            ),
                        },
                        "questions": {
                            "type": "array",
                            "items": question,
                            "minItems": 1,
                            "maxItems": QUESTIONS_MAX,
                        },
                        "links": post["links"],
                    },
                    "required": ["title", "context_md", "questions"],
                    "additionalProperties": False,
                },
            },
        }


class SysUserInboxListTool(Tool):
    """List recent Inbox items. Dispatched to ``GET /v1/inbox/items``."""

    @classmethod
    def name(cls) -> str:
        """:returns: ``"sys_user_inbox_list"``."""
        return "sys_user_inbox_list"

    @classmethod
    def description(cls) -> str:
        """:returns: Human-readable description of the tool."""
        return (
            f"List the user's Inbox items from the last {USER_INBOX_LIST_WINDOW_DAYS} days in "
            "every status, with each item's topic and how the user responded: read, done (an "
            "action taken, answered, or already done), or a Dismiss reason (useful, not relevant, "
            "incorrect, not now). A withdrawn item was taken back by its posting agent. "
            "Use it before posting to avoid repeats and to learn what the "
            "user wants."
        )

    def get_schema(self) -> dict[str, Any]:
        """:returns: The OpenAI-format tool schema."""
        return {
            "type": "function",
            "function": {
                "name": self.name(),
                "description": self.description(),
                "parameters": {
                    "type": "object",
                    "properties": {},
                    "required": [],
                    "additionalProperties": False,
                },
            },
        }


class SysUserInboxWithdrawTool(Tool):
    """Take back an open item. Dispatched to ``POST /v1/inbox/items/{id}/withdraw``."""

    @classmethod
    def name(cls) -> str:
        """:returns: ``"sys_user_inbox_withdraw"``."""
        return "sys_user_inbox_withdraw"

    @classmethod
    def description(cls) -> str:
        """:returns: Human-readable description of the tool."""
        return (
            "Withdraw an open Inbox item you posted when it was answered here or events "
            "overtook it. The user will no longer see it in their Inbox. To change an item, "
            "withdraw it and post the new version. If withdrawn is false, the item was "
            "already closed; read its resolution to see how the user responded."
        )

    def get_schema(self) -> dict[str, Any]:
        """:returns: The OpenAI-format tool schema."""
        return {
            "type": "function",
            "function": {
                "name": self.name(),
                "description": self.description(),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "item_id": {
                            "type": "string",
                            "description": (
                                "The item's id, from sys_user_inbox_post or sys_user_inbox_list."
                            ),
                        },
                    },
                    "required": ["item_id"],
                    "additionalProperties": False,
                },
            },
        }
