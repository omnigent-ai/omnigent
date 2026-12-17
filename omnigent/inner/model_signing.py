"""Fail-closed request reconstruction for the model signer."""

from __future__ import annotations

import json
import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from urllib.parse import urlsplit

from .model_egress import FrozenModelRoute

_HEADER_NAME = re.compile(r"\A[!#$%&'*+\-.^_`|~0-9A-Za-z]+\Z")
_REJECTED_HEADERS = frozenset(
    {
        "expect",
        "proxy-authorization",
        "te",
        "trailer",
        "transfer-encoding",
        "upgrade",
        "x-http-method-override",
        "x-original-url",
        "x-rewrite-url",
    }
)
_HOP_BY_HOP_HEADERS = frozenset({"connection", "keep-alive"})

# Responses-protocol tool types the provider runs without reaching another host. Anything else
# (``mcp``, ``web_search``, ``file_search``, ``code_interpreter``, hosted shells, ...) makes the
# provider connect out on the request's behalf, past the sandbox's egress rules.
_INFERENCE_TOOL_TYPES = frozenset(
    {"custom", "function", "image_generation", "local_shell", "namespace", "tool_search"}
)
_TOOL_LIST_KEYS = frozenset({"tools", "additional_tools"})
# Caller-authored schemas: their property names are data, not fetch instructions.
_SCHEMA_KEYS = frozenset({"parameters", "input_schema", "schema", "format"})


class SigningRejected(ValueError):
    """A request failed signer authorization or reconstruction."""


# Prefix of the event lines the signer child writes to stderr. The supervisor logs only these,
# so the child's other failures stay opaque.
SIGNER_EVENT_PREFIX = "omnigent-signer-event "

# The error code of the 403 the signer sends for a refused request. Clients key on it so a
# refusal is not reported as an expired credential.
SIGNING_REJECTED_ERROR_CODE = "SIGNING_REJECTED"
# Shaped for both the Anthropic and the OpenAI error readers. The message is static: the
# reason stays in the signer, not in the sandbox's transcript.
SIGNING_REJECTED_BODY = (
    b'{"type":"error","error":{"type":"signing_rejected","code":"SIGNING_REJECTED",'
    b'"message":"SIGNING_REJECTED: the model request was refused by the model signing policy. '
    b'This is not an authentication failure."}}'
)


@dataclass(frozen=True)
class SignedModelRequest:
    """Reconstructed upstream request with credential-bearing fields redacted."""

    method: str
    host: str
    path: str
    body: bytes = field(repr=False)
    headers: tuple[tuple[str, str], ...] = field(repr=False)
    # Tool declaration types removed from the body because the signer does not allow them.
    dropped_tool_types: tuple[str, ...] = ()

    def header(self, name: str) -> str | None:
        """Return one reconstructed header value by case-insensitive name."""
        lowered = name.lower()
        for header_name, value in self.headers:
            if header_name.lower() == lowered:
                return value
        return None

    def __repr__(self) -> str:
        return (
            f"SignedModelRequest(method={self.method!r}, host={self.host!r}, "
            f"path={self.path!r}, body_bytes={len(self.body)})"
        )


def reconstruct_signed_request(
    *,
    route: FrozenModelRoute,
    placeholder: str,
    bearer_token: str,
    method: str,
    connect_host: str,
    sni_host: str,
    request_host: str,
    target: str,
    headers: Sequence[tuple[str, str]],
    body: bytes,
    max_body_bytes: int = 10 * 1024 * 1024,
    trusted_headers: Sequence[tuple[str, str]] = (),
) -> SignedModelRequest:
    """Authorize and rebuild one queryless JSON model request.

    :param trusted_headers: Headers from the signer's launch metadata, appended as-is.
    """
    _validate_secret_value(placeholder, label="placeholder")
    _validate_secret_value(bearer_token, label="bearer token")
    if placeholder in target:
        raise SigningRejected("placeholder is not allowed in the request target")

    parsed_target = urlsplit(target)
    if (
        not target.startswith("/")
        or parsed_target.scheme
        or parsed_target.netloc
        or parsed_target.fragment
    ):
        raise SigningRejected("request target must be an origin-form path")
    if not route.matches(
        method=method,
        host=request_host,
        path=parsed_target.path,
        query=parsed_target.query,
    ):
        raise SigningRejected("request is outside the frozen model route")

    expected_host = route.host
    if any(
        candidate.lower() != expected_host for candidate in (connect_host, sni_host, request_host)
    ):
        raise SigningRejected("CONNECT, SNI, and inner request authority must match")

    normalized = _validate_headers(headers, placeholder)
    authorization = normalized.get("authorization", [])
    if authorization != [f"Bearer {placeholder}"]:
        raise SigningRejected("exactly one Bearer session placeholder is required")

    content_types = normalized.get("content-type", [])
    if content_types != ["application/json"]:
        raise SigningRejected("Content-Type must be exactly application/json")
    if "content-encoding" in normalized:
        raise SigningRejected("compressed request bodies are not supported")
    if len(normalized.get("content-length", [])) > 1:
        raise SigningRejected("duplicate Content-Length is not allowed")

    if max_body_bytes < 1 or len(body) > max_body_bytes:
        raise SigningRejected("request body exceeds the configured limit")
    payload = _validate_json_body(body)
    dropped = _reject_provider_side_fetches(payload)
    if dropped:
        # Re-serialize only when a declaration was removed, so an unchanged body is forwarded
        # byte for byte.
        try:
            body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode()
        except UnicodeEncodeError as exc:
            # A lone surrogate escape parses but has no UTF-8 encoding.
            raise SigningRejected("request body contains text that can't be encoded") from exc

    rebuilt: list[tuple[str, str]] = [
        ("Host", expected_host),
        ("Authorization", f"Bearer {bearer_token}"),
        ("Content-Type", "application/json"),
        ("Content-Length", str(len(body))),
    ]
    accept = normalized.get("accept", [])
    if len(accept) > 1:
        raise SigningRejected("duplicate Accept is not allowed")
    if accept:
        rebuilt.append(("Accept", accept[0]))
    rebuilt.extend(trusted_headers)

    return SignedModelRequest(
        method=route.method,
        host=expected_host,
        path=route.path,
        headers=tuple(rebuilt),
        body=body,
        dropped_tool_types=tuple(sorted(set(dropped))),
    )


def _validate_headers(
    headers: Sequence[tuple[str, str]],
    placeholder: str,
) -> dict[str, list[str]]:
    normalized: dict[str, list[str]] = {}
    for name, value in headers:
        if _HEADER_NAME.fullmatch(name) is None:
            raise SigningRejected("request contains an invalid header name")
        if any(char in value for char in ("\r", "\n", "\x00")):
            raise SigningRejected("request contains an invalid header value")
        lowered = name.lower()
        if lowered in _REJECTED_HEADERS:
            raise SigningRejected(f"header {name!r} is not supported")
        if lowered == "forwarded" or lowered.startswith(("x-forwarded-", "proxy-")):
            raise SigningRejected(f"routing header {name!r} is not allowed")
        if lowered == "connection" and "upgrade" in value.lower():
            raise SigningRejected("protocol upgrades are not supported")
        if lowered != "authorization" and placeholder in value:
            raise SigningRejected("placeholder is not allowed in forwarded headers")
        if lowered not in _HOP_BY_HOP_HEADERS:
            normalized.setdefault(lowered, []).append(value)
    return normalized


def _validate_secret_value(value: str, *, label: str) -> None:
    if not value or any(char.isspace() or ord(char) < 0x20 for char in value):
        raise SigningRejected(f"{label} is malformed")


def _unique_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
    # Duplicate keys would let this check and the provider read different values.
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate JSON key {key!r}")
        result[key] = value
    return result


def _validate_json_body(body: bytes) -> object:
    """Parse ``body`` as one JSON document with unique keys and return it."""
    try:
        text = body.decode("utf-8")
        return json.loads(
            text,
            object_pairs_hook=_unique_keys,
            parse_constant=lambda value: (_ for _ in ()).throw(
                ValueError(f"invalid JSON constant {value}")
            ),
        )
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError, RecursionError) as exc:
        raise SigningRejected("request body must be one valid JSON document") from exc


_TOO_DEEPLY_NESTED = "request body is nested too deeply"


def _reject_provider_side_fetches(payload: object) -> list[str]:
    """Refuse a Responses-protocol body that makes the provider fetch another host.

    The signer forwards the body under the owner's real credential, so any field that tells the
    provider to connect out (an MCP server, a hosted search or fetch tool, a remote image or file,
    a stored prompt) would carry sandbox data past ``allow_network``/``egress_rules``.
    """
    if isinstance(payload, dict) and isinstance(payload.get("prompt"), dict):
        raise SigningRejected("stored prompt references are not supported")
    dropped: list[str] = []
    try:
        _walk_responses_body(
            payload, parent_key=None, enforce_tools=True, root=True, dropped=dropped
        )
    except RecursionError as exc:
        raise SigningRejected(_TOO_DEEPLY_NESTED) from exc
    return dropped


def _walk_responses_body(
    node: object,
    *,
    parent_key: str | None,
    enforce_tools: bool,
    root: bool = False,
    history: bool = False,
    dropped: list[str] | None = None,
) -> None:
    # Only the request-level ``input`` is replayed history. ``mcp_list_tools`` items there list
    # tools the provider already imported and declare nothing it runs; every other tool
    # declaration, including tool-search ``additional_tools``, keeps the allowlist.
    if isinstance(node, dict):
        for key, value in node.items():
            if key in _SCHEMA_KEYS:
                continue
            if key == "file_url" and value not in (None, ""):
                raise SigningRejected("file URLs are not supported")
            if key == "image_url":
                url = value.get("url") if isinstance(value, dict) else value
                if isinstance(url, str) and url and not url.startswith("data:"):
                    raise SigningRejected("only inline data: image URLs are supported")
            _walk_responses_body(
                value,
                parent_key=key,
                enforce_tools=enforce_tools,
                history=root and key == "input",
                dropped=dropped,
            )
    elif isinstance(node, list):
        kept: list[object] = []
        for item in node:
            exempt = history and isinstance(item, dict) and item.get("type") == "mcp_list_tools"
            item_enforce = enforce_tools and not exempt
            if item_enforce and parent_key in _TOOL_LIST_KEYS and isinstance(item, dict):
                if item.get("type") not in _INFERENCE_TOOL_TYPES:
                    # Drop it rather than refuse the request: the provider never sees the
                    # declaration, and a new client tool type does not fail every turn.
                    if dropped is None:
                        raise SigningRejected(f"tool type {item.get('type')!r} is not supported")
                    dropped.append(str(item.get("type")))
                    continue
            _walk_responses_body(
                item, parent_key=parent_key, enforce_tools=item_enforce, dropped=dropped
            )
            kept.append(item)
        if len(kept) != len(node):
            node[:] = kept


def reject_claude_provider_side_fetches(payload: dict[str, object]) -> None:
    """Refuse a Messages-protocol body that makes the provider fetch another host.

    Rejects non-empty ``mcp_servers`` (the provider connects to each URL with the given
    token), ``web_fetch*`` tools, and ``url`` sources in ``system`` or ``messages`` content,
    including those nested in tool results and documents. Tool and MCP declarations are
    checked wherever they appear, including ``tools`` added mid-conversation in ``messages``.
    """
    if payload.get("mcp_servers"):
        raise SigningRejected("MCP connector servers are not supported")
    _reject_claude_web_fetch_tools(payload.get("tools"))
    try:
        for key in ("system", "messages"):
            _walk_claude_content(payload.get(key))
    except RecursionError as exc:
        raise SigningRejected(_TOO_DEEPLY_NESTED) from exc


def _reject_claude_web_fetch_tools(tools: object) -> None:
    if isinstance(tools, list):
        for tool in tools:
            tool_type = tool.get("type") if isinstance(tool, dict) else None
            if isinstance(tool_type, str) and tool_type.startswith("web_fetch"):
                raise SigningRejected("provider-side web fetch tools are not supported")


def _walk_claude_content(node: object) -> None:
    if isinstance(node, dict):
        source = node.get("source")
        if isinstance(source, dict) and source.get("type") == "url":
            raise SigningRejected("URL content sources are not supported")
        is_tool_use = node.get("type") == "tool_use"
        for key, value in node.items():
            # A tool_use input holds caller-chosen arguments, not content the provider reads.
            if key in _SCHEMA_KEYS or (is_tool_use and key == "input"):
                continue
            if key == "tools":
                _reject_claude_web_fetch_tools(value)
            if key == "mcp_servers" and value:
                raise SigningRejected("MCP connector servers are not supported")
            _walk_claude_content(value)
    elif isinstance(node, list):
        for item in node:
            _walk_claude_content(item)
