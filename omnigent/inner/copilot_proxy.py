"""Loopback proxy that serves Copilot inference to the Claude and Codex harnesses.

GitHub Copilot's inference API (CAPI) already speaks the Anthropic Messages
(``/v1/messages``) and OpenAI Responses (``/responses``) wire formats, but it
needs a GitHub token, a per-account endpoint, dotted Claude model ids and a
short allow-list of ``anthropic-beta`` flags. This proxy hides those details so
a harness can treat it as an ordinary provider::

    harness --(Bearer <nonce>)--> 127.0.0.1:<port> --(Bearer <github token>)--> CAPI

The proxy binds ``127.0.0.1`` on a random port and requires a random per-process
nonce, so only processes that were handed the nonce can use the GitHub token.
The harness never sees the real token. One proxy is shared per process (see
:func:`ensure_copilot_proxy`); request bodies and SSE streams are forwarded
without buffering.
"""

from __future__ import annotations

import hmac
import json
import logging
import re
import secrets
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from http.client import HTTPResponse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

logger = logging.getLogger(__name__)

GITHUB_API_URL = "https://api.github.com"
DEFAULT_COPILOT_API_URL = "https://api.githubcopilot.com"

# Headers CAPI expects from an editor-style client.
_CAPI_HEADERS = {
    "Editor-Version": "vscode/1.99.0",
    "Editor-Plugin-Version": "copilot-chat/0.26.0",
    "X-GitHub-Api-Version": "2025-05-01",
    "User-Agent": "omnigent-copilot-proxy",
}

# Beta families CAPI is known to honor; any other ``anthropic-beta`` flag is
# dropped (CAPI rejects unknown flags with a 400).
_SUPPORTED_ANTHROPIC_BETAS = (
    "interleaved-thinking",
    "context-management",
    "advanced-tool-use",
    "per-turn-control",
    "thinking-display-updates",
)

_ENDPOINT_CACHE_TTL_SECONDS = 600.0
_TOKEN_CACHE_TTL_SECONDS = 30.0
_UPSTREAM_TIMEOUT_SECONDS = 600.0
_STREAM_CHUNK_BYTES = 8192

_DATE_SUFFIX_RE = re.compile(r"-\d{8}$")
_NEW_CLAUDE_ID_RE = re.compile(r"^claude-(opus|sonnet|haiku|fable)-(\d+)(?:[-.](\d+))?(-1m)?$")
_OLD_CLAUDE_ID_RE = re.compile(r"^claude-(\d+)-(\d+)-(opus|sonnet|haiku)$")


def to_copilot_model_id(model: str) -> str:
    """Convert an Anthropic-style Claude model id to Copilot's dotted form.

    :param model: The model id the client sent, e.g.
        ``"claude-haiku-4-5-20251001"``.
    :returns: The id CAPI expects, e.g. ``"claude-haiku-4.5"``; unrecognised
        ids (including non-Claude models) are returned unchanged.
    """
    # Claude Code appends ``[1m]`` to request the 1M-context variant; CAPI has no such id.
    base = _DATE_SUFFIX_RE.sub("", model.lower().removesuffix("[1m]"))
    new_style = _NEW_CLAUDE_ID_RE.match(base)
    if new_style:
        family, major, minor, suffix = new_style.groups()
        version = f"{major}.{minor}" if minor else major
        return f"claude-{family}-{version}{suffix or ''}"
    old_style = _OLD_CLAUDE_ID_RE.match(base)
    if old_style:
        major, minor, family = old_style.groups()
        return f"claude-{major}.{minor}-{family}"
    return model


def filter_supported_betas(header_value: str) -> str | None:
    """Keep only the ``anthropic-beta`` flags CAPI honors.

    :param header_value: The inbound header, e.g.
        ``"interleaved-thinking-2025-05-14,claude-code-20250219"``.
    :returns: The comma-joined supported flags, or ``None`` when none remain
        (the header must then be omitted).
    """
    kept = [
        flag
        for flag in (part.strip() for part in header_value.split(","))
        if flag and any(flag.startswith(f"{name}-") for name in _SUPPORTED_ANTHROPIC_BETAS)
    ]
    return ",".join(kept) if kept else None


@dataclass(frozen=True)
class CopilotProxyHandle:
    """How a harness reaches a running :class:`CopilotProxy`.

    :param base_url: Server root, e.g. ``"http://127.0.0.1:54321"`` (no trailing
        slash). Anthropic clients use it as-is; OpenAI clients append ``/v1``.
    :param nonce: Secret the client sends as its API key / bearer token.
    """

    base_url: str
    nonce: str


class CopilotProxy:
    """A local Anthropic + OpenAI facade in front of GitHub Copilot.

    :param token_provider: Called per request to get the current GitHub token
        (so rotation and late configuration work); ``None`` means none is
        available and requests fail with 401.
    """

    def __init__(self, token_provider: Callable[[], str | None]) -> None:
        self._token_provider = token_provider
        self._nonce = secrets.token_hex(32)
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self._endpoint_cache: dict[str, tuple[str, float]] = {}
        self._token_cache: tuple[str | None, float] = (None, 0.0)

    @property
    def handle(self) -> CopilotProxyHandle:
        """The base URL and nonce for a started proxy."""
        if self._server is None:
            raise RuntimeError("CopilotProxy is not started")
        host, port = self._server.server_address[:2]
        return CopilotProxyHandle(base_url=f"http://{host!s}:{port}", nonce=self._nonce)

    def start(self) -> CopilotProxyHandle:
        """Bind ``127.0.0.1`` on a free port and serve in a daemon thread."""
        proxy = self

        class Handler(_CopilotRequestHandler):
            owner = proxy

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._server.daemon_threads = True
        self._thread = threading.Thread(
            target=self._server.serve_forever, name="copilot-proxy", daemon=True
        )
        self._thread.start()
        logger.info("Copilot proxy listening on %s", self.handle.base_url)
        return self.handle

    def stop(self) -> None:
        """Stop serving and release the port."""
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None

    def is_authorized(self, authorization: str | None, api_key: str | None) -> bool:
        """Check the client's credential against the nonce.

        Claude clients send the key as ``x-api-key`` or ``Authorization:
        Bearer``; Codex sends a bearer token. Both are accepted.
        """
        candidates = [api_key]
        if authorization and authorization.startswith("Bearer "):
            candidates.append(authorization[len("Bearer ") :])
        return any(
            value is not None and hmac.compare_digest(value.encode(), self._nonce.encode())
            for value in candidates
        )

    def upstream_token(self) -> str | None:
        """The GitHub token, cached briefly so each request avoids a config read."""
        token, fetched_at = self._token_cache
        now = time.monotonic()
        if now - fetched_at > _TOKEN_CACHE_TTL_SECONDS or token is None:
            token = self._token_provider()
            self._token_cache = (token, now)
        return token

    def api_base(self, token: str) -> str:
        """Discover (and cache) the Copilot API base URL for *token*.

        Consumer and enterprise accounts are served from different hosts; the
        right one comes from ``GET /copilot_internal/user``.
        """
        now = time.monotonic()
        with self._lock:
            cached = self._endpoint_cache.get(token)
            if cached is not None and now - cached[1] < _ENDPOINT_CACHE_TTL_SECONDS:
                return cached[0]
        request = urllib.request.Request(
            f"{GITHUB_API_URL}/copilot_internal/user",
            headers={"Authorization": f"Bearer {token}", **_CAPI_HEADERS},
        )
        api = DEFAULT_COPILOT_API_URL
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                info = json.load(response)
            discovered = info.get("endpoints", {}).get("api")
            if isinstance(discovered, str) and discovered:
                api = discovered.rstrip("/")
        except (urllib.error.URLError, TimeoutError, ValueError) as exc:
            logger.warning("Copilot endpoint discovery failed (%s); using default", exc)
        with self._lock:
            self._endpoint_cache[token] = (api, now)
        return api


class _CopilotRequestHandler(BaseHTTPRequestHandler):
    """Routes inbound Anthropic / OpenAI requests to Copilot."""

    owner: CopilotProxy
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: object) -> None:
        logger.debug("copilot-proxy %s", format % args)

    def _send_json(self, status: int, payload: dict[str, object]) -> None:
        data = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _send_error(self, status: int, error_type: str, message: str) -> None:
        self._send_json(
            status, {"type": "error", "error": {"type": error_type, "message": message}}
        )

    def _read_body(self) -> bytes:
        return self.rfile.read(int(self.headers.get("Content-Length") or 0))

    def _authorized(self) -> bool:
        return self.owner.is_authorized(
            self.headers.get("Authorization"), self.headers.get("x-api-key")
        )

    def do_HEAD(self) -> None:
        # Claude Code probes ``HEAD /api/hello`` for connectivity.
        self.send_response(200)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self) -> None:
        path = self.path.split("?")[0]
        if path == "/":
            self.send_response(200)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"ok")
        elif not self._authorized():
            self._send_error(401, "authentication_error", "Invalid authentication")
        elif path in ("/v1/models", "/models"):
            self._forward("GET", "/models", None, {})
        else:
            self._send_error(404, "not_found_error", f"No route for GET {path}")

    def do_POST(self) -> None:
        path = self.path.split("?")[0]
        body = self._read_body()
        if not self._authorized():
            self._send_error(401, "authentication_error", "Invalid authentication")
        elif path == "/v1/messages":
            self._handle_messages(body)
        elif path in ("/v1/responses", "/responses", "//responses"):
            self._forward("POST", "/responses", body, {})
        elif path == "/v1/messages/count_tokens":
            self._send_error(501, "api_error", "count_tokens is not supported by Copilot")
        else:
            self._send_error(404, "not_found_error", f"No route for POST {path}")

    def _handle_messages(self, body: bytes) -> None:
        try:
            payload = json.loads(body)
            model = payload["model"]
        except (ValueError, KeyError, TypeError):
            self._send_error(
                400, "invalid_request_error", "Request body must be JSON with a model"
            )
            return
        payload["model"] = to_copilot_model_id(str(model))
        extra = {"anthropic-version": self.headers.get("anthropic-version", "2023-06-01")}
        betas = filter_supported_betas(self.headers.get("anthropic-beta", ""))
        if betas:
            extra["anthropic-beta"] = betas
        self._forward("POST", "/v1/messages", json.dumps(payload).encode(), extra)

    def _forward(self, method: str, path: str, body: bytes | None, extra: dict[str, str]) -> None:
        token = self.owner.upstream_token()
        logger.debug("copilot-proxy forwarding %s %s (token=%s)", method, path, bool(token))
        if not token:
            self._send_error(
                401,
                "authentication_error",
                "No GitHub token is configured for the Copilot provider",
            )
            return
        headers = {
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            **_CAPI_HEADERS,
            **extra,
        }
        request = urllib.request.Request(
            self.owner.api_base(token) + path, data=body, headers=headers, method=method
        )
        try:
            response: HTTPResponse = urllib.request.urlopen(
                request, timeout=_UPSTREAM_TIMEOUT_SECONDS
            )
        except urllib.error.HTTPError as exc:
            logger.warning("Copilot returned %s for %s", exc.code, path)
            response = exc  # type: ignore[assignment]  # HTTPError is a readable response
        except (urllib.error.URLError, TimeoutError) as exc:
            self._send_error(502, "api_error", f"Copilot is unreachable: {exc}")
            return
        self._relay(response)

    def _relay(self, response: HTTPResponse) -> None:
        """Stream the upstream response back chunk by chunk (SSE-safe)."""
        self.send_response(response.status)
        self.send_header("Content-Type", response.headers.get("Content-Type", "application/json"))
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True
        try:
            while chunk := response.read1(_STREAM_CHUNK_BYTES):
                self.wfile.write(chunk)
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            logger.debug("client disconnected mid-stream")
        finally:
            response.close()


_shared_lock = threading.Lock()
_shared_proxy: CopilotProxy | None = None


def ensure_copilot_proxy(token_provider: Callable[[], str | None]) -> CopilotProxyHandle:
    """Start this process's shared Copilot proxy on first use and return its handle.

    :param token_provider: Supplies the GitHub token per request; only the first
        call's provider is used.
    :returns: The running proxy's base URL and nonce.
    """
    global _shared_proxy
    with _shared_lock:
        if _shared_proxy is None:
            proxy = CopilotProxy(token_provider)
            proxy.start()
            _shared_proxy = proxy
        return _shared_proxy.handle
