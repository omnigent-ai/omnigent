"""Shared test helpers for the native-harness policy hooks.

Used by both ``tests/harnesses/claude_native/test_claude_native_hook.py`` and
``tests/harnesses/codex_native/test_codex_native_hook.py`` so the policy-server stubs
live in one place and can't drift if new modes are added.
"""

from __future__ import annotations

import json
from collections.abc import Callable

import httpx
import pytest


def make_failing_client(mode: str) -> type:
    """
    Build an ``httpx.Client`` stub that fails the policy POST a given way.

    :param mode: One of ``"connect_error"`` (POST raises), ``"non_2xx"``
        (503 → ``raise_for_status``), ``"empty_body"`` (200, no content),
        or ``"malformed_json"`` (200, non-JSON body).
    :returns: A class usable as a drop-in for :class:`httpx.Client`.
    """

    class _FailingHttpxClient:
        def __init__(self, *, headers: dict[str, str], timeout: object, **_kwargs: object) -> None:
            del headers, timeout

        def __enter__(self) -> _FailingHttpxClient:
            return self

        def __exit__(self, *args: object) -> None:
            del args

        def post(self, url: str, *, json: dict[str, object]) -> httpx.Response:
            del json
            req = httpx.Request("POST", url)
            if mode == "connect_error":
                raise httpx.ConnectError("AP unreachable", request=req)
            if mode == "non_2xx":
                return httpx.Response(503, text="upstream down", request=req)
            if mode == "empty_body":
                return httpx.Response(200, content=b"", request=req)
            return httpx.Response(200, text="not json at all", request=req)

    return _FailingHttpxClient


def make_verdict_client(verdict: dict[str, object]) -> type:
    """
    Build an ``httpx.Client`` stub that answers every policy POST with *verdict*.

    :param verdict: ``EvaluationResponse`` body to return with status 200, e.g.
        ``{"result": "POLICY_ACTION_ALLOW", "allow_cache_seconds": 60.0}``.
    :returns: A class usable as a drop-in for :class:`httpx.Client`.
    """
    body = json.dumps(verdict)

    class _VerdictHttpxClient:
        def __init__(self, *, headers: dict[str, str], timeout: object, **_kwargs: object) -> None:
            del headers, timeout

        def __enter__(self) -> _VerdictHttpxClient:
            return self

        def __exit__(self, *args: object) -> None:
            del args

        def post(self, url: str, *, json: dict[str, object]) -> httpx.Response:
            del json
            return httpx.Response(200, text=body, request=httpx.Request("POST", url))

    return _VerdictHttpxClient


def route_policy_client_to(
    monkeypatch: pytest.MonkeyPatch, handler: Callable[[httpx.Request], httpx.Response]
) -> None:
    """
    Send the hook's real ``httpx.Client`` traffic to ``handler`` instead of the network.

    Unlike the stubs above, requests are serialized by httpx as in production, so
    encoding failures and oversized bodies are exercised.

    :param monkeypatch: pytest monkeypatch fixture.
    :param handler: Answers each request, e.g. returns ``httpx.Response(200, ...)``.
    """
    real_client = httpx.Client

    def client_factory(**kwargs: object) -> httpx.Client:
        return real_client(transport=httpx.MockTransport(handler), **kwargs)

    monkeypatch.setattr(httpx, "Client", client_factory)
