"""Tests for GitHub access-token resolution + refresh (the credential broker core).

The refresh path is the most sensitive logic in the broker: it must always
vend a currently-valid token, and it must fail *soft* (return ``None`` / keep a
still-valid token) rather than raise — a transient GitHub blip in the last few
minutes of a token's life must not turn into a 500 from the host endpoint.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import httpx
import pytest

from omnigent.db.utils import now_epoch
from omnigent.server import github_identity as gi
from omnigent.server.github_app import GitHubAppError, GitHubTokenSet


class _Conn:
    def __init__(self, access_token, refresh_token, token_expires_at) -> None:
        self.access_token = access_token
        self.refresh_token = refresh_token
        self.token_expires_at = token_expires_at
        self.github_login = "octocat"


class _Store:
    def __init__(self, conn: _Conn | None) -> None:
        self._conn = conn
        self.updated: list[GitHubTokenSet] = []
        self.raise_on_update = False

    def get(self, user_id: str, with_tokens: bool = False) -> _Conn | None:
        return self._conn

    def update_tokens(self, user_id: str, tokens: GitHubTokenSet) -> None:
        if self.raise_on_update:
            raise RuntimeError("db down")
        self.updated.append(tokens)


class _Client:
    def __init__(self, result: GitHubTokenSet | None = None, exc: Exception | None = None) -> None:
        self._result = result
        self._exc = exc
        self.calls = 0

    async def refresh_token(self, refresh_token: str) -> GitHubTokenSet:
        self.calls += 1
        if self._exc is not None:
            raise self._exc
        assert self._result is not None
        return self._result


def _resolve(store: _Store, client: _Client) -> str | None:
    return asyncio.run(gi.resolve_access_token("u@example.com", store=store, client=client))  # type: ignore[arg-type]


def _fresh(access_token: str) -> GitHubTokenSet:
    return GitHubTokenSet(access_token, "ghr_new", now_epoch() + 28800, None, "repo")


def test_no_connection_returns_none() -> None:
    assert _resolve(_Store(None), _Client()) is None


def test_non_expiring_token_used_as_is() -> None:
    client = _Client()
    assert _resolve(_Store(_Conn("ghu_live", "ghr", None)), client) == "ghu_live"
    assert client.calls == 0  # no refresh attempted


def test_token_with_distant_expiry_used_as_is() -> None:
    client = _Client()
    conn = _Conn("ghu_live", "ghr", now_epoch() + 10_000)
    assert _resolve(_Store(conn), client) == "ghu_live"
    assert client.calls == 0


def test_near_expiry_refreshes_and_persists() -> None:
    store = _Store(_Conn("ghu_old", "ghr", now_epoch() + 60))  # inside the 300s margin
    client = _Client(result=_fresh("ghu_new"))
    assert _resolve(store, client) == "ghu_new"
    assert client.calls == 1
    assert store.updated and store.updated[0].access_token == "ghu_new"


def test_refresh_rejected_keeps_still_valid_token() -> None:
    # GitHub rejects the refresh, but the current token has life left: use it.
    store = _Store(_Conn("ghu_old", "ghr", now_epoch() + 120))
    assert _resolve(store, _Client(exc=GitHubAppError("bad refresh"))) == "ghu_old"


def test_transient_network_error_does_not_raise_and_keeps_token() -> None:
    # The P1 core: an httpx timeout during refresh must not escape as a 500.
    store = _Store(_Conn("ghu_old", "ghr", now_epoch() + 120))
    assert _resolve(store, _Client(exc=httpx.TimeoutException("slow"))) == "ghu_old"
    assert _resolve(store, _Client(exc=httpx.ConnectError("down"))) == "ghu_old"


def test_expired_and_refresh_fails_returns_none() -> None:
    store = _Store(_Conn("ghu_dead", "ghr", now_epoch() - 10))  # already lapsed
    assert _resolve(store, _Client(exc=httpx.ConnectError("down"))) is None


def test_no_refresh_token_near_expiry_uses_still_valid() -> None:
    client = _Client()
    store = _Store(_Conn("ghu_old", None, now_epoch() + 120))
    assert _resolve(store, client) == "ghu_old"
    assert client.calls == 0  # nothing to refresh with


def test_no_refresh_token_expired_returns_none() -> None:
    store = _Store(_Conn("ghu_dead", None, now_epoch() - 10))
    assert _resolve(store, _Client()) is None


def test_persist_failure_still_returns_refreshed_token() -> None:
    # A DB write error after a successful refresh must not drop the new token.
    store = _Store(_Conn("ghu_old", "ghr", now_epoch() + 60))
    store.raise_on_update = True
    assert _resolve(store, _Client(result=_fresh("ghu_new"))) == "ghu_new"


def _bind(host: str, body: dict[str, object], requested: str | None) -> dict[str, object]:
    from omnigent.git_providers.github_host import parse_github_host

    config = SimpleNamespace(github=parse_github_host(host, None))
    return gi.bind_github_credential_host(body, config=config, requested_host=requested)


_SECRET: dict[str, object] = {"connected": True, "owner": "u@example.com", "token": "ghu_live"}


def test_enterprise_secret_needs_the_request_to_name_the_host() -> None:
    withheld = {"connected": True, "owner": "u@example.com", "host": "ghe.example.com"}
    # A client that predates host binding names no host, which means github.com.
    assert _bind("ghe.example.com", _SECRET, None) == withheld
    assert _bind("ghe.example.com", _SECRET, "github.com") == withheld
    assert _bind("ghe.example.com", _SECRET, "GHE.example.com") == {
        **withheld,
        "token": "ghu_live",
    }
    # Not connected still names the host, so the sandbox clears the right helper.
    assert _bind("ghe.example.com", {"connected": False}, None) == {
        "connected": False,
        "host": "ghe.example.com",
    }


def test_github_com_response_is_unchanged_unless_another_host_is_named() -> None:
    assert _bind("github.com", _SECRET, None) == _SECRET
    assert _bind("github.com", _SECRET, "github.com") == _SECRET
    assert _bind("github.com", _SECRET, "ghe.example.com") == {
        "connected": True,
        "owner": "u@example.com",
    }


def test_configured_host_falls_back_to_the_environment_not_github_com(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A config stand-in without a host must not turn a GHES server into github.com.
    monkeypatch.setenv("OMNIGENT_GITHUB_HOST", "ghe.example.com")
    assert gi.configured_github_host(None) == "ghe.example.com"
    assert gi.configured_github_host(SimpleNamespace()) == "ghe.example.com"
