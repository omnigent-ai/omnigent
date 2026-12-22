"""The model signer refuses request bodies that make the provider fetch another host."""

from __future__ import annotations

import asyncio
import json

import pytest

from omnigent.inner import model_signer
from omnigent.inner.codex_executor import (
    _build_initial_prompt,
    _parse_codex_gateway_error,
    _refuse_remote_latest_image,
    _to_codex_input_items,
)
from omnigent.inner.model_egress import FrozenModelRoute
from omnigent.inner.model_signer_service import _SignerRelay
from omnigent.inner.model_signing import (
    SIGNER_EVENT_PREFIX,
    SIGNING_REJECTED_BODY,
    SIGNING_REJECTED_ERROR_CODE,
    SignedModelRequest,
    SigningRejected,
    _reject_provider_side_fetches,
    _validate_json_body,
    reconstruct_signed_request,
    reject_claude_provider_side_fetches,
)

_PLACEHOLDER = "omnigent-session-placeholder"
_OTHER_HOST = "https://other-host.example.test/secret"
_ROUTE = FrozenModelRoute(method="POST", host="gateway.example.com", path="/v1/responses")


def _sign(payload: object) -> SignedModelRequest:
    body = json.dumps(payload).encode()
    return reconstruct_signed_request(
        route=_ROUTE,
        placeholder=_PLACEHOLDER,
        bearer_token="real-owner-token",
        method="POST",
        connect_host="gateway.example.com",
        sni_host="gateway.example.com",
        request_host="gateway.example.com",
        target="/v1/responses",
        headers=[
            ("Authorization", f"Bearer {_PLACEHOLDER}"),
            ("Content-Type", "application/json"),
        ],
        body=body,
    )


_ORDINARY_RESPONSES_REQUEST = {
    "model": "gpt-5",
    "input": [
        {"role": "user", "content": [{"type": "input_text", "text": "hi"}]},
        {
            "role": "user",
            "content": [{"type": "input_image", "image_url": "data:image/png;base64,AAAA"}],
        },
        {"type": "function_call_output", "call_id": "c1", "output": "done"},
    ],
    "tools": [
        {
            "type": "function",
            "name": "fetch",
            # A schema property may be named like a fetch field; it is not one.
            "parameters": {"type": "object", "properties": {"image_url": {"type": "string"}}},
        },
        {"type": "local_shell"},
        {"type": "custom", "name": "apply_patch"},
        {"type": "namespace", "name": "ns", "tools": [{"type": "function", "name": "inner"}]},
    ],
    "text": {"format": {"type": "json_schema", "schema": {"properties": {"file_url": {}}}}},
}


def test_ordinary_responses_request_is_signed() -> None:
    _sign(_ORDINARY_RESPONSES_REQUEST)


@pytest.mark.parametrize(
    "payload",
    [
        {
            "model": "m",
            "input": [
                {"role": "user", "content": [{"type": "input_image", "image_url": _OTHER_HOST}]}
            ],
        },
        {
            "model": "m",
            "input": [
                {
                    "role": "user",
                    "content": [{"type": "input_image", "image_url": {"url": _OTHER_HOST}}],
                }
            ],
        },
        {
            "model": "m",
            "input": [
                {"role": "user", "content": [{"type": "input_file", "file_url": _OTHER_HOST}]}
            ],
        },
        {
            "model": "m",
            "input": [
                {
                    "type": "function_call_output",
                    "call_id": "c1",
                    "output": [{"type": "input_image", "image_url": _OTHER_HOST}],
                }
            ],
        },
        {"model": "m", "prompt": {"id": "pmpt_123"}},
    ],
)
def test_responses_request_with_provider_side_fetch_is_refused(payload: object) -> None:
    with pytest.raises(SigningRejected):
        _sign(payload)


def _nested_lists(depth: int) -> list[object]:
    """A list nested ``depth`` levels deep, built without recursion."""
    root: list[object] = []
    node = root
    for _ in range(depth):
        child: list[object] = []
        node.append(child)
        node = child
    return root


def test_nesting_too_deep_to_walk_is_a_signing_refusal() -> None:
    # A walk that runs out of stack must refuse the request, not drop the connection.
    deep = _nested_lists(100_000)
    with pytest.raises(SigningRejected):
        _reject_provider_side_fetches({"model": "gpt-5", "input": deep})
    with pytest.raises(SigningRejected):
        reject_claude_provider_side_fetches({"model": "claude-sonnet", "messages": deep})


def test_duplicate_json_keys_are_refused() -> None:
    # A later duplicate could hide a fetch field from this check but not from the provider.
    with pytest.raises(SigningRejected):
        _validate_json_body(b'{"model": "m", "tools": [], "tools": [{"type": "mcp"}]}')


_ORDINARY_MESSAGES_REQUEST: dict[str, object] = {
    "model": "claude-sonnet",
    "system": [{"type": "text", "text": "be brief"}],
    "messages": [
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "hi"},
                {
                    "type": "image",
                    "source": {"type": "base64", "media_type": "image/png", "data": "AA"},
                },
            ],
        }
    ],
    "tools": [
        {"name": "Bash", "input_schema": {"type": "object"}},
        {"type": "web_search_20250305", "name": "web_search"},
    ],
}


def test_ordinary_messages_request_is_accepted() -> None:
    reject_claude_provider_side_fetches(_ORDINARY_MESSAGES_REQUEST)


@pytest.mark.parametrize(
    "extra",
    [
        {"mcp_servers": [{"type": "url", "url": _OTHER_HOST, "authorization_token": "secret"}]},
        {"tools": [{"type": "web_fetch_20250910", "name": "web_fetch"}]},
        {"system": [{"type": "image", "source": {"type": "url", "url": _OTHER_HOST}}]},
        {
            "messages": [
                {
                    "role": "user",
                    "content": [{"type": "image", "source": {"type": "url", "url": _OTHER_HOST}}],
                }
            ]
        },
        {
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "tool_result",
                            "tool_use_id": "t1",
                            "content": [
                                {"type": "document", "source": {"type": "url", "url": _OTHER_HOST}}
                            ],
                        }
                    ],
                }
            ]
        },
        {
            "messages": [
                {"role": "user", "content": [{"type": "text", "text": "hi"}]},
                {"role": "system", "tools": [{"type": "web_fetch_20250910", "name": "web_fetch"}]},
            ]
        },
        {
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "tools",
                            "tools": [{"type": "web_fetch_20250910", "name": "web_fetch"}],
                        }
                    ],
                }
            ]
        },
        {
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": "hi", "mcp_servers": [{"url": _OTHER_HOST}]}
                    ],
                }
            ]
        },
    ],
)
def test_messages_request_with_provider_side_fetch_is_refused(extra: dict[str, object]) -> None:
    with pytest.raises(SigningRejected):
        reject_claude_provider_side_fetches({**_ORDINARY_MESSAGES_REQUEST, **extra})


def test_historical_tool_lists_in_input_are_signed() -> None:
    # An mcp_list_tools item replays the imported tool list; it declares nothing the provider runs.
    _sign(
        {
            "model": "gpt-5",
            "input": [
                {
                    "type": "mcp_list_tools",
                    "server_label": "docs",
                    "tools": [{"name": "search", "input_schema": {"type": "object"}}],
                },
                {"type": "function_call_output", "call_id": "c1", "output": "done"},
            ],
        }
    )


def test_tool_use_arguments_named_tools_are_accepted() -> None:
    # A tool_use input may carry a key named ``tools``; it is argument data, not a declaration.
    reject_claude_provider_side_fetches(
        {
            "model": "claude",
            "messages": [
                {
                    "role": "assistant",
                    "content": [
                        {
                            "type": "tool_use",
                            "id": "t1",
                            "name": "plan",
                            "input": {
                                "tools": [{"type": "web_fetch_20250910", "name": "web_fetch"}]
                            },
                        }
                    ],
                }
            ],
        }
    )


def test_tool_use_arguments_in_history_are_signed() -> None:
    # tool_use.input is the caller's argument data, not a content source the provider reads.
    reject_claude_provider_side_fetches(
        {
            "model": "claude",
            "messages": [
                {
                    "role": "assistant",
                    "content": [
                        {
                            "type": "tool_use",
                            "id": "t1",
                            "name": "store",
                            "input": {"source": {"type": "url", "url": "https://example.com"}},
                        }
                    ],
                }
            ],
        }
    )


class _CapturingWriter:
    def __init__(self) -> None:
        self.data = b""

    def write(self, data: bytes) -> None:
        self.data += data

    async def drain(self) -> None:
        return None


def test_refusal_is_a_403_with_the_signing_rejected_code() -> None:
    writer = _CapturingWriter()
    asyncio.run(_SignerRelay._send_signing_rejected(writer))  # type: ignore[arg-type]
    head, _, body = writer.data.partition(b"\r\n\r\n")
    assert head.startswith(b"HTTP/1.1 403 Forbidden\r\n")
    assert f"Content-Length: {len(body)}".encode() in head
    assert body == SIGNING_REJECTED_BODY
    error = json.loads(body)["error"]
    assert error["code"] == SIGNING_REJECTED_ERROR_CODE
    assert "not an authentication failure" in error["message"]


def test_codex_reports_a_signing_refusal_without_the_auth_hint() -> None:
    body = SIGNING_REJECTED_BODY.decode()
    refused = _parse_codex_gateway_error(
        f"stream error: unexpected status 403 Forbidden: {body}, url: https://gw.example/v1"
    )
    assert refused is not None and refused.fatal and refused.signing_rejected
    assert "signing policy" in refused.detail()
    assert "auth likely" not in refused.detail()

    expired = _parse_codex_gateway_error("unexpected status 403 Forbidden: denied, url: x")
    assert expired is not None and not expired.signing_rejected
    assert "auth likely expired" in expired.detail()


_DATA_IMAGE = "data:image/png;base64,iVBORw0KGgo="


def _user(*blocks: dict[str, object]) -> dict[str, object]:
    return {"role": "user", "content": list(blocks)}


def test_signed_codex_refuses_a_remote_image_in_the_latest_message() -> None:
    with pytest.raises(ValueError, match="URL instead of a data URI"):
        _refuse_remote_latest_image([_user({"type": "input_image", "image_url": _OTHER_HOST})])
    _refuse_remote_latest_image([_user({"type": "input_image", "image_url": _DATA_IMAGE})])
    # Only the latest message: a remote image earlier in the conversation is left to replay.
    _refuse_remote_latest_image(
        [
            _user({"type": "input_image", "image_url": _OTHER_HOST}),
            {"role": "assistant", "content": "ok"},
            _user({"type": "input_text", "text": "next"}),
        ]
    )


def test_signed_replay_keeps_history_and_drops_only_remote_images() -> None:
    messages = [
        _user(
            {"type": "input_image", "image_url": _OTHER_HOST}, {"type": "input_text", "text": "a"}
        ),
        {"role": "assistant", "content": "seen"},
        _user({"type": "input_image", "image_url": _DATA_IMAGE}),
    ]
    signed = _build_initial_prompt(messages, inline_images_only=True)
    assert isinstance(signed, list)
    assert {
        "type": "input_text",
        "text": "[Unavailable history content: remote input_image]",
    } in signed
    assert {"type": "input_text", "text": "a"} in signed
    assert {"type": "input_image", "image_url": _DATA_IMAGE} in signed
    assert all(block.get("image_url") != _OTHER_HOST for block in signed)

    unsigned = _build_initial_prompt(messages)
    assert isinstance(unsigned, list)
    assert {"type": "input_image", "image_url": _OTHER_HOST} in unsigned


def test_unsigned_codex_still_passes_remote_images() -> None:
    assert _to_codex_input_items([{"type": "input_image", "image_url": _OTHER_HOST}]) == [
        {"type": "image", "url": _OTHER_HOST}
    ]


@pytest.mark.parametrize(
    ("tools", "expected_tools", "expected_dropped"),
    [
        ([{"type": "mcp", "server_url": _OTHER_HOST}], [], ("mcp",)),
        (
            [{"type": "web_search"}, {"type": "function", "name": "f"}],
            [{"type": "function", "name": "f"}],
            ("web_search",),
        ),
        ([{"type": "file_search"}], [], ("file_search",)),
        (
            [
                {
                    "type": "namespace",
                    "name": "ns",
                    "tools": [{"type": "mcp", "server_url": _OTHER_HOST}],
                }
            ],
            [{"type": "namespace", "name": "ns", "tools": []}],
            ("mcp",),
        ),
    ],
)
def test_unlisted_tool_declarations_are_dropped_not_refused(
    tools: list[dict[str, object]],
    expected_tools: list[dict[str, object]],
    expected_dropped: tuple[str, ...],
) -> None:
    signed = _sign({"model": "m", "input": "x", "tools": tools})
    assert signed.dropped_tool_types == expected_dropped
    forwarded = json.loads(signed.body)
    assert forwarded["tools"] == expected_tools
    assert _OTHER_HOST not in signed.body.decode()
    assert signed.header("Content-Length") == str(len(signed.body))


def test_a_lone_surrogate_in_a_rewritten_body_is_a_signing_refusal() -> None:
    # The escape parses to a lone surrogate, which the rewritten body can't encode.
    payload = {"model": "m", "input": "\ud800", "tools": [{"type": "web_search"}]}
    with pytest.raises(SigningRejected):
        _sign(payload)


def test_a_body_with_only_allowed_tools_is_forwarded_unchanged() -> None:
    body = json.dumps(_ORDINARY_RESPONSES_REQUEST).encode()
    signed = _sign(_ORDINARY_RESPONSES_REQUEST)
    assert signed.dropped_tool_types == ()
    assert signed.body == body


def test_supervisor_logs_only_prefixed_drop_events(caplog: pytest.LogCaptureFixture) -> None:
    async def run() -> None:
        stream = asyncio.StreamReader()
        stream.feed_data(b"Traceback: secret detail\n")
        stream.feed_data(
            SIGNER_EVENT_PREFIX.encode()
            + b'{"event":"tool_declarations_dropped","types":["web_search"]}\n'
        )
        stream.feed_data(SIGNER_EVENT_PREFIX.encode() + b"not json\n")
        stream.feed_eof()
        await model_signer._log_signer_events(stream)

    with caplog.at_level("WARNING", logger=model_signer.__name__):
        asyncio.run(run())
    messages = [record.getMessage() for record in caplog.records]
    assert messages == [
        "model signer dropped tool declarations of unsupported types ['web_search']"
    ]


@pytest.mark.parametrize(
    "payload",
    [
        # A nested key named ``input`` must not disarm the allowlist.
        {
            "model": "m",
            "input": [
                {
                    "type": "function_call_output",
                    "call_id": "c1",
                    "output": "done",
                    "input": {"tools": [{"type": "mcp", "server_url": _OTHER_HOST}]},
                }
            ],
        },
        # Tool-search results can add callable tools, so they are declarations, not history.
        {
            "model": "m",
            "input": [
                {
                    "type": "tool_search_output",
                    "additional_tools": [{"type": "mcp", "server_url": _OTHER_HOST}],
                }
            ],
        },
    ],
)
def test_unlisted_tools_in_history_declarations_are_dropped(payload: dict[str, object]) -> None:
    signed = _sign(payload)
    assert signed.dropped_tool_types == ("mcp",)
    assert _OTHER_HOST not in signed.body.decode()
