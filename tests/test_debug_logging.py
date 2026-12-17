"""Tests for the client-side debug-log sink."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import queue
import random
import signal
import subprocess
import sys
import threading
import time
import uuid
import weakref
from collections.abc import Callable, Iterator
from pathlib import Path

import httpx
import pytest

from omnigent import debug_logging as dl

_INSERT_URL = (
    "https://3272836215725701.zerobus.us-west-2.cloud.databricks.com"
    "/zerobus/v1/tables/omnigents.omnigent_daniel.omnigent_debug_logs/insert"
)
_TABLE = "omnigents.omnigent_daniel.omnigent_debug_logs"


@pytest.fixture
def _configured_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(dl.CLIENT_ID_ENV_VAR, "cid")
    monkeypatch.setenv(dl.CLIENT_SECRET_ENV_VAR, "secret")
    monkeypatch.setenv(dl.WORKSPACE_URL_ENV_VAR, "https://ws.cloud.databricks.com/")
    monkeypatch.setenv(dl.ENDPOINT_ENV_VAR, _INSERT_URL)


@pytest.fixture(autouse=True)
def _linger_not_ended(monkeypatch: pytest.MonkeyPatch) -> None:
    # A server shutdown ends the linger for the rest of the process, and an
    # integration may install a linger provider; start each test as a fresh
    # process would.
    monkeypatch.setattr(dl, "_linger_ended", False, raising=False)
    monkeypatch.setattr(dl, "_linger_provider", None, raising=False)


@pytest.fixture(autouse=True)
def _clear_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (
        dl.CLIENT_ID_ENV_VAR,
        dl.CLIENT_SECRET_ENV_VAR,
        dl.CLIENT_SECRET_COMMAND_ENV_VAR,
        dl.WORKSPACE_URL_ENV_VAR,
        dl.ENDPOINT_ENV_VAR,
        dl.USER_ID_ENV_VAR,
        dl.PRIMARY_SESSION_ID_ENV_VAR,
        dl.RUNNER_ID_ENV_VAR,
        dl.ORIGIN_WORKSPACE_ID_ENV_VAR,
        dl.APP_NAME_ENV_VAR,
        dl.SERVER_URL_ENV_VAR,
        dl.SSE_LOG_TO_FILE_ENV_VAR,
    ):
        monkeypatch.delenv(name, raising=False)


def test_disabled_without_env() -> None:
    assert dl.config_from_env() is None


def test_config_parses_table_and_workspace_id(_configured_env: None) -> None:
    config = dl.config_from_env()
    assert config is not None
    assert config.table == _TABLE
    assert config.workspace_id == "3272836215725701"
    # Trailing slash on the workspace URL is trimmed so token minting can append.
    assert config.workspace_url == "https://ws.cloud.databricks.com"


def test_config_accepts_client_secret_command(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(dl.CLIENT_ID_ENV_VAR, "cid")
    monkeypatch.setenv(dl.CLIENT_SECRET_COMMAND_ENV_VAR, "credential-helper --format raw")
    monkeypatch.setenv(dl.WORKSPACE_URL_ENV_VAR, "https://ws.cloud.databricks.com")
    monkeypatch.setenv(dl.ENDPOINT_ENV_VAR, _INSERT_URL)

    config = dl.config_from_env()

    assert config is not None
    assert config.client_secret is None
    assert config.client_secret_command == ("credential-helper", "--format", "raw")


def test_config_rejects_two_client_secret_sources(
    monkeypatch: pytest.MonkeyPatch, _configured_env: None
) -> None:
    monkeypatch.setenv(dl.CLIENT_SECRET_COMMAND_ENV_VAR, "credential-helper")
    assert dl.config_from_env() is None


def test_client_secret_command_is_lazy_and_memory_cached(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(dl.CLIENT_ID_ENV_VAR, "cid")
    monkeypatch.setenv(dl.CLIENT_SECRET_COMMAND_ENV_VAR, "credential-helper --format raw")
    monkeypatch.setenv(dl.WORKSPACE_URL_ENV_VAR, "https://ws.cloud.databricks.com")
    monkeypatch.setenv(dl.ENDPOINT_ENV_VAR, _INSERT_URL)
    config = dl.config_from_env()
    assert config is not None

    command_calls: list[tuple[str, ...]] = []

    def run(command: tuple[str, ...], **kwargs: object) -> object:
        command_calls.append(command)
        assert kwargs["stdin"] is dl.subprocess.DEVNULL
        return type("Completed", (), {"returncode": 0, "stdout": "secret-from-provider\n"})()

    class Client:
        def post(self, _url: str, **kwargs: object) -> httpx.Response:
            assert kwargs["auth"] == ("cid", "secret-from-provider")
            return httpx.Response(200, json={"access_token": "token", "expires_in": 3600})

    monkeypatch.setattr(dl.subprocess, "run", run)
    source = dl._TokenSource(config, Client())  # type: ignore[arg-type]
    assert command_calls == []

    assert source.token() == "token"
    assert source.token() == "token"
    assert command_calls == [("credential-helper", "--format", "raw")]


@pytest.mark.parametrize(
    "error",
    [
        dl.subprocess.TimeoutExpired("credential-helper", 30),
        UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte"),
    ],
    ids=["timeout", "invalid-encoding"],
)
def test_client_secret_command_errors_do_not_escape(
    monkeypatch: pytest.MonkeyPatch, error: BaseException
) -> None:
    monkeypatch.setenv(dl.CLIENT_ID_ENV_VAR, "cid")
    monkeypatch.setenv(dl.CLIENT_SECRET_COMMAND_ENV_VAR, "credential-helper")
    monkeypatch.setenv(dl.WORKSPACE_URL_ENV_VAR, "https://ws.cloud.databricks.com")
    monkeypatch.setenv(dl.ENDPOINT_ENV_VAR, _INSERT_URL)
    config = dl.config_from_env()
    assert config is not None

    def run(*_: object, **__: object) -> object:
        raise error

    monkeypatch.setattr(dl.subprocess, "run", run)
    source = dl._TokenSource(config, client=None)  # type: ignore[arg-type]
    assert source.token() is None


@pytest.mark.parametrize(("returncode", "stdout"), [(1, "secret\n"), (0, " \n")])
def test_client_secret_command_rejects_unsuccessful_or_empty_output(
    monkeypatch: pytest.MonkeyPatch, returncode: int, stdout: str
) -> None:
    monkeypatch.setenv(dl.CLIENT_ID_ENV_VAR, "cid")
    monkeypatch.setenv(dl.CLIENT_SECRET_COMMAND_ENV_VAR, "credential-helper")
    monkeypatch.setenv(dl.WORKSPACE_URL_ENV_VAR, "https://ws.cloud.databricks.com")
    monkeypatch.setenv(dl.ENDPOINT_ENV_VAR, _INSERT_URL)
    config = dl.config_from_env()
    assert config is not None

    def run(*_: object, **__: object) -> object:
        return type("Completed", (), {"returncode": returncode, "stdout": stdout})()

    monkeypatch.setattr(dl.subprocess, "run", run)
    source = dl._TokenSource(config, client=None)  # type: ignore[arg-type]
    assert source.token() is None


def test_token_mint_auth_rejection_reruns_client_secret_command(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(dl.CLIENT_ID_ENV_VAR, "cid")
    monkeypatch.setenv(dl.CLIENT_SECRET_COMMAND_ENV_VAR, "credential-helper")
    monkeypatch.setenv(dl.WORKSPACE_URL_ENV_VAR, "https://ws.cloud.databricks.com")
    monkeypatch.setenv(dl.ENDPOINT_ENV_VAR, _INSERT_URL)
    config = dl.config_from_env()
    assert config is not None
    secrets = iter(("old-secret", "new-secret"))
    command_calls = 0

    def run(*_: object, **__: object) -> object:
        nonlocal command_calls
        command_calls += 1
        return type("Completed", (), {"returncode": 0, "stdout": next(secrets)})()

    class Client:
        def __init__(self) -> None:
            self.auth: list[object] = []

        def post(self, _url: str, **kwargs: object) -> httpx.Response:
            self.auth.append(kwargs["auth"])
            if len(self.auth) == 1:
                return httpx.Response(401, text="invalid client")
            return httpx.Response(200, json={"access_token": "token", "expires_in": 3600})

    monkeypatch.setattr(dl.subprocess, "run", run)
    client = Client()
    source = dl._TokenSource(config, client)  # type: ignore[arg-type]

    assert source.token() is None
    assert source.token() == "token"
    assert command_calls == 2
    assert client.auth == [("cid", "old-secret"), ("cid", "new-secret")]


def _set_command_credential_env(monkeypatch: pytest.MonkeyPatch, client_id: str | None) -> None:
    if client_id is not None:
        monkeypatch.setenv(dl.CLIENT_ID_ENV_VAR, client_id)
    monkeypatch.setenv(dl.CLIENT_SECRET_COMMAND_ENV_VAR, "credential-helper")
    monkeypatch.setenv(dl.WORKSPACE_URL_ENV_VAR, "https://workspace.example.com")
    monkeypatch.setenv(dl.ENDPOINT_ENV_VAR, _INSERT_URL)


class _RecordingMintClient:
    """Accepts every token mint and records the basic-auth pair it was sent."""

    def __init__(self) -> None:
        self.auth: list[object] = []

    def post(self, url: str, **kwargs: object) -> httpx.Response:
        self.auth.append(kwargs["auth"])
        return httpx.Response(200, json={"access_token": "token", "expires_in": 3600})


def test_config_accepts_client_secret_command_without_client_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _set_command_credential_env(monkeypatch, client_id=None)

    config = dl.config_from_env()

    assert config is not None
    assert config.client_id is None
    assert config.client_secret_command == ("credential-helper",)


def test_config_requires_client_id_with_static_secret(
    monkeypatch: pytest.MonkeyPatch, _configured_env: None
) -> None:
    monkeypatch.delenv(dl.CLIENT_ID_ENV_VAR)
    assert dl.config_from_env() is None


@pytest.mark.parametrize(
    ("env_client_id", "stdout", "expected_auth"),
    [
        ("client-env", "secret-a\n", ("client-env", "secret-a")),
        (
            "client-env",
            '{"client_id": "client-a", "client_secret": "secret-a"}\n',
            ("client-a", "secret-a"),
        ),
        (None, '{"client_id": "client-a", "client_secret": "secret-a"}', ("client-a", "secret-a")),
        ("client-env", '{"client_secret": "secret-a"}', ("client-env", "secret-a")),
        # JSON-looking output that is not a valid credential object is a bare secret.
        ("client-env", "{secret-a", ("client-env", "{secret-a")),
        ("client-env", '{"client_id": "client-a"}', ("client-env", '{"client_id": "client-a"}')),
        (
            "client-env",
            '{"client_id": "", "client_secret": "secret-a"}',
            ("client-env", '{"client_id": "", "client_secret": "secret-a"}'),
        ),
    ],
    ids=[
        "bare-secret",
        "json-client-id-overrides-env",
        "json-client-id-without-env",
        "json-without-client-id-uses-env",
        "invalid-json",
        "json-without-secret",
        "json-empty-client-id",
    ],
)
def test_client_secret_command_output_selects_client_credentials(
    monkeypatch: pytest.MonkeyPatch,
    env_client_id: str | None,
    stdout: str,
    expected_auth: tuple[str, str],
) -> None:
    _set_command_credential_env(monkeypatch, env_client_id)
    config = dl.config_from_env()
    assert config is not None

    def run(*_: object, **__: object) -> object:
        return type("Completed", (), {"returncode": 0, "stdout": stdout})()

    monkeypatch.setattr(dl.subprocess, "run", run)
    client = _RecordingMintClient()
    source = dl._TokenSource(config, client)  # type: ignore[arg-type]

    assert source.token() == "token"
    assert client.auth == [expected_auth]


_DEEPLY_NESTED_JSON = '{"a": ' + "[" * 100_000 + "]" * 100_000 + "}"


@pytest.mark.parametrize(
    "first_output",
    [
        pytest.param("secret-a", id="bare-secret"),
        # json.loads raises RecursionError here; it must fall back to a bare secret.
        pytest.param(_DEEPLY_NESTED_JSON, id="deeply-nested-json"),
    ],
)
def test_bare_secret_without_any_client_id_holds_rows_and_retries(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, first_output: str
) -> None:
    monkeypatch.setattr(dl, "_diag_last", {})
    caplog.set_level(logging.WARNING, logger=dl.__name__)
    _set_command_credential_env(monkeypatch, client_id=None)
    outputs = iter((first_output, '{"client_id": "client-a", "client_secret": "secret-a"}'))
    command_calls = 0

    def run(*_: object, **__: object) -> object:
        nonlocal command_calls
        command_calls += 1
        return type("Completed", (), {"returncode": 0, "stdout": next(outputs)})()

    class Client(_RecordingMintClient):
        def __init__(self) -> None:
            super().__init__()
            self.inserted: list[object] = []

        def post(self, url: str, **kwargs: object) -> httpx.Response:
            if url.endswith("/oidc/v1/token"):
                return super().post(url, **kwargs)
            self.inserted.append(kwargs["content"])
            return httpx.Response(200)

    monkeypatch.setattr(dl.subprocess, "run", run)
    client = Client()
    sink = _bare_zerobus_sink(client)
    batch: list[dl.DebugLogRow] = [{"message": "startup"}]

    sink._post(batch)

    assert client.auth == []
    assert sink._has_held_rows()
    assert sink._mint_backoff_s == dl._MINT_RETRY_INITIAL_S
    messages = [record.getMessage() for record in caplog.records]
    assert any("returned no client id" in message for message in messages)
    assert not any("secret-a" in message for message in messages)

    sink._mint_retry_at = 0.0  # backoff elapsed
    sink._post([])

    assert command_calls == 2
    assert client.auth == [("client-a", "secret-a")]
    assert client.inserted == [json.dumps(batch)]


def test_rerun_client_secret_command_switches_client_id_and_secret_together(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _set_command_credential_env(monkeypatch, client_id="client-env")
    config = dl.config_from_env()
    assert config is not None
    outputs = iter(
        (
            '{"client_id": "client-a", "client_secret": "secret-a"}',
            '{"client_id": "client-b", "client_secret": "secret-b"}',
            "secret-c",
        )
    )

    def run(*_: object, **__: object) -> object:
        return type("Completed", (), {"returncode": 0, "stdout": next(outputs)})()

    monkeypatch.setattr(dl.subprocess, "run", run)
    client = _RecordingMintClient()
    source = dl._TokenSource(config, client)  # type: ignore[arg-type]

    for _ in range(3):
        assert source.token() == "token"
        source.invalidate()

    assert client.auth == [
        ("client-a", "secret-a"),
        ("client-b", "secret-b"),
        ("client-env", "secret-c"),
    ]


def test_insert_auth_rejection_refreshes_credentials_and_retries_same_batch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(dl.CLIENT_ID_ENV_VAR, "cid")
    monkeypatch.setenv(dl.CLIENT_SECRET_COMMAND_ENV_VAR, "credential-helper")
    monkeypatch.setenv(dl.WORKSPACE_URL_ENV_VAR, "https://ws.cloud.databricks.com")
    monkeypatch.setenv(dl.ENDPOINT_ENV_VAR, _INSERT_URL)
    config = dl.config_from_env()
    assert config is not None
    secrets = iter(("old-secret", "new-secret"))
    command_calls = 0

    def run(*_: object, **__: object) -> object:
        nonlocal command_calls
        command_calls += 1
        return type("Completed", (), {"returncode": 0, "stdout": next(secrets)})()

    class Client:
        def __init__(self) -> None:
            self.insert_payloads: list[object] = []

        def post(self, url: str, **kwargs: object) -> httpx.Response:
            if url.endswith("/oidc/v1/token"):
                secret = kwargs["auth"][1]  # type: ignore[index]
                return httpx.Response(
                    200, json={"access_token": f"token-for-{secret}", "expires_in": 3600}
                )
            self.insert_payloads.append(kwargs["content"])
            if len(self.insert_payloads) == 1:
                assert kwargs["headers"] == {  # type: ignore[comparison-overlap]
                    "Authorization": "Bearer token-for-old-secret",
                    "Content-Type": "application/json",
                }
                return httpx.Response(401, text="expired token")
            assert kwargs["headers"] == {  # type: ignore[comparison-overlap]
                "Authorization": "Bearer token-for-new-secret",
                "Content-Type": "application/json",
            }
            return httpx.Response(200)

    monkeypatch.setattr(dl.subprocess, "run", run)
    client = Client()
    sink = object.__new__(dl.ZerobusLogHandler)
    sink._config = config
    sink._client = client  # type: ignore[assignment]
    sink._tokens = dl._TokenSource(config, client)  # type: ignore[arg-type]
    sink._delivered_any = False
    sink._reset_held_rows()
    batch: list[dl.DebugLogRow] = [{"message": "same batch"}]

    sink._post(batch)

    assert command_calls == 2
    assert client.insert_payloads == [json.dumps(batch), json.dumps(batch)]


def _command_secret_sink(
    monkeypatch: pytest.MonkeyPatch,
    outcomes: list[int],
    token_bodies: list[object] | None = None,
    insert_statuses: list[int] | None = None,
) -> tuple[dl.ZerobusLogHandler, list[str], list[int]]:
    """A worker-less sink whose secret command exits with *outcomes* in turn.

    Token mints answer with *token_bodies* in turn, the last one repeating;
    inserts answer with *insert_statuses* in turn, then 200. Only accepted
    inserts are recorded.
    """
    bodies = token_bodies or [{"access_token": "token", "expires_in": 3600}]
    statuses = iter(insert_statuses or [])
    mints: list[object] = []
    monkeypatch.setenv(dl.CLIENT_ID_ENV_VAR, "cid")
    monkeypatch.setenv(dl.CLIENT_SECRET_COMMAND_ENV_VAR, "credential-helper")
    monkeypatch.setenv(dl.WORKSPACE_URL_ENV_VAR, "https://workspace.example.com")
    monkeypatch.setenv(dl.ENDPOINT_ENV_VAR, _INSERT_URL)
    inserted: list[str] = []
    command_calls: list[int] = []

    def run(*_: object, **__: object) -> object:
        returncode = outcomes[min(len(command_calls), len(outcomes) - 1)]
        command_calls.append(returncode)
        return type("Completed", (), {"returncode": returncode, "stdout": "secret"})()

    class Client:
        def post(self, url: str, **kwargs: object) -> httpx.Response:
            if url.endswith("/oidc/v1/token"):
                body = bodies[min(len(mints), len(bodies) - 1)]
                mints.append(body)
                return httpx.Response(200, json=body)
            status = next(statuses, 200)
            if status == 200:
                inserted.append(kwargs["content"])  # type: ignore[arg-type]
            return httpx.Response(status)

    monkeypatch.setattr(dl.subprocess, "run", run)
    return _bare_zerobus_sink(Client()), inserted, command_calls


def test_mint_failure_holds_rows_and_delivers_them_after_backoff(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sink, inserted, command_calls = _command_secret_sink(monkeypatch, [1, 0])
    first: list[dl.DebugLogRow] = [{"message": "startup"}]
    second: list[dl.DebugLogRow] = [{"message": "later"}]

    sink._post(first)
    assert inserted == []
    assert sink._has_held_rows()
    assert sink._mint_backoff_s == dl._MINT_RETRY_INITIAL_S

    # Inside the backoff window rows queue up without re-running the helper.
    sink._post(second)
    assert command_calls == [1]
    assert inserted == []

    sink._mint_retry_at = 0.0  # backoff elapsed
    sink._post([])
    assert command_calls == [1, 0]
    assert inserted == [json.dumps([*first, *second])]
    assert not sink._has_held_rows()
    assert sink._mint_backoff_s == 0.0


def test_mint_failure_backoff_grows_and_held_rows_stay_bounded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(dl, "_HELD_MAX_RECORDS", 3)
    sink, inserted, command_calls = _command_secret_sink(monkeypatch, [1])

    backoffs: list[float] = []
    for index in range(6):
        sink._mint_retry_at = 0.0
        sink._post([{"message": f"row-{index}"}])
        backoffs.append(sink._mint_backoff_s)

    assert inserted == []
    assert len(command_calls) == 6
    assert [row["message"] for row in sink._held_rows] == ["row-3", "row-4", "row-5"]
    # Failures double the backoff from its floor until the ceiling caps it.
    assert backoffs == [5.0, 10.0, 20.0, 40.0, 80.0, dl._MINT_RETRY_MAX_S]
    assert dl._MINT_RETRY_MAX_S == 120.0


def test_held_rows_cap_keeps_the_newest_production_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    sink, _, _ = _command_secret_sink(monkeypatch, [1])
    rows: list[dl.DebugLogRow] = [{"message": f"row-{index}"} for index in range(1_001)]

    sink._post(rows)

    assert dl._HELD_MAX_RECORDS == 1_000
    assert list(sink._held_rows) == rows[1:]


@pytest.mark.parametrize(
    "malformed",
    [
        {"access_token": "token", "expires_in": "invalid"},
        {"access_token": "token", "expires_in": None},
        ["not", "an", "object"],
    ],
)
def test_malformed_mint_response_preserves_held_rows(
    monkeypatch: pytest.MonkeyPatch, malformed: object
) -> None:
    valid = {"access_token": "token", "expires_in": 3600}
    sink, inserted, command_calls = _command_secret_sink(
        monkeypatch, [1, 0], token_bodies=[malformed, valid]
    )
    held: list[dl.DebugLogRow] = [{"message": "startup"}]
    sink._post(held)
    assert command_calls == [1]

    # The helper recovers but the token response is unusable: keep holding.
    sink._mint_retry_at = 0.0
    sink._post([])
    assert inserted == []
    assert [row["message"] for row in sink._held_rows] == ["startup"]

    sink._mint_retry_at = 0.0
    sink._post([])
    assert inserted == [json.dumps(held)]
    assert not sink._has_held_rows()


def test_held_rows_are_dropped_not_retried_during_shutdown_drain(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(dl, "_diag_last", {})
    caplog.set_level(logging.WARNING, logger=dl.__name__)
    sink, inserted, command_calls = _command_secret_sink(monkeypatch, [1])
    sink._post([{"message": "startup"}])
    sink._drain_deadline = time.monotonic() + 5.0

    with pytest.raises(dl._ShutdownDeadline) as dropped:
        sink._post([])

    assert dropped.value.rows == 1
    # An unresolved secret command is never run under the shutdown deadline.
    assert command_calls == [1]
    assert inserted == []
    assert not sink._has_held_rows()
    # The earlier "holding" diag must not throttle away the drop notice.
    messages = [record.getMessage() for record in caplog.records]
    assert any("holding 1 row(s)" in message for message in messages)
    assert any("dropping 1 held row(s)" in message for message in messages)


def test_mint_failure_mid_batch_holds_only_the_unsent_chunks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(dl, "_BATCH_MAX_RECORDS", 1)
    # The first token is already stale, so the second chunk re-mints and fails.
    sink, inserted, _ = _command_secret_sink(
        monkeypatch, [0], token_bodies=[{"access_token": "token", "expires_in": 0}, {}]
    )
    rows: list[dl.DebugLogRow] = [{"message": "sent"}, {"message": "held"}]

    sink._post(rows)

    assert inserted == [json.dumps(rows[:1])]
    assert list(sink._held_rows) == rows[1:]


def test_insert_401_then_failed_remint_holds_the_batch(monkeypatch: pytest.MonkeyPatch) -> None:
    sink, inserted, command_calls = _command_secret_sink(
        monkeypatch, [0, 1, 0], insert_statuses=[401]
    )
    batch: list[dl.DebugLogRow] = [{"message": "rejected"}]

    sink._post(batch)
    assert command_calls == [0, 1]  # the 401 dropped the cached secret
    assert inserted == []
    assert list(sink._held_rows) == batch

    sink._mint_retry_at = 0.0
    sink._post([])
    assert inserted == [json.dumps(batch)]
    assert not sink._has_held_rows()


def test_post_reraises_shutdown_deadline_with_the_unsent_row_count(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(dl, "_BATCH_MAX_RECORDS", 1)
    sink, _, _ = _command_secret_sink(monkeypatch, [0])
    chunk_calls: list[int] = []

    def post_chunk(chunk: list[dl.DebugLogRow]) -> bool:
        chunk_calls.append(len(chunk))
        if len(chunk_calls) == 2:
            raise dl._ShutdownDeadline(len(chunk))
        return True

    monkeypatch.setattr(sink, "_post_chunk", post_chunk)

    with pytest.raises(dl._ShutdownDeadline) as dropped:
        sink._post([{"message": f"row-{index}"} for index in range(3)])

    assert chunk_calls == [1, 1]
    assert dropped.value.rows == 2


def test_unexpected_chunk_error_drops_only_that_chunk(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(dl, "_diag_last", {})
    monkeypatch.setattr(dl, "_BATCH_MAX_RECORDS", 1)
    caplog.set_level(logging.WARNING, logger=dl.__name__)
    sink, inserted, _ = _command_secret_sink(monkeypatch, [0])
    later: list[dl.DebugLogRow] = [{"message": "later"}]

    sink._post([{"message": object()}, *later])  # the first row is not JSON-serializable

    assert inserted == [json.dumps(later)]
    assert not sink._has_held_rows()
    messages = [record.getMessage() for record in caplog.records]
    assert any("dropped 1 row(s) after an unexpected upload error" in m for m in messages)


def test_uploader_delivers_held_rows_on_idle_tick(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(dl.CLIENT_ID_ENV_VAR, "cid")
    monkeypatch.setenv(dl.CLIENT_SECRET_COMMAND_ENV_VAR, "credential-helper")
    monkeypatch.setenv(dl.WORKSPACE_URL_ENV_VAR, "https://workspace.example.com")
    monkeypatch.setenv(dl.ENDPOINT_ENV_VAR, _INSERT_URL)
    monkeypatch.setattr(dl.DebugLogHandler, "_FLUSH_WAIT", 0.01)
    monkeypatch.setattr(dl, "_MINT_RETRY_INITIAL_S", 0.05)
    outcomes = iter((1, 0))
    delivered = threading.Event()
    payloads: list[str] = []

    def run(*_: object, **__: object) -> object:
        returncode = next(outcomes, 0)
        return type("Completed", (), {"returncode": returncode, "stdout": "secret"})()

    class Client:
        def post(self, url: str, **kwargs: object) -> httpx.Response:
            if url.endswith("/oidc/v1/token"):
                return httpx.Response(200, json={"access_token": "token", "expires_in": 3600})
            payloads.append(kwargs["content"])  # type: ignore[arg-type]
            delivered.set()
            return httpx.Response(200)

        def close(self) -> None:
            pass

    monkeypatch.setattr(dl.subprocess, "run", run)
    monkeypatch.setattr(dl.httpx, "Client", lambda **_: Client())
    config = dl.config_from_env()
    assert config is not None
    sink = dl.ZerobusLogHandler(config, "runner")
    try:
        record = logging.LogRecord("omnigent.test", logging.INFO, __file__, 1, "early", (), None)
        sink.emit(record)

        # No further rows arrive: the held row is retried on its own.
        assert delivered.wait(timeout=2.0)
        assert [row["message"] for row in json.loads(payloads[0])] == ["early"]
    finally:
        sink.close()


def test_client_secret_command_runs_on_uploader_thread(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(dl.CLIENT_ID_ENV_VAR, "cid")
    monkeypatch.setenv(dl.CLIENT_SECRET_COMMAND_ENV_VAR, "credential-helper")
    monkeypatch.setenv(dl.WORKSPACE_URL_ENV_VAR, "https://ws.cloud.databricks.com")
    monkeypatch.setenv(dl.ENDPOINT_ENV_VAR, _INSERT_URL)
    monkeypatch.setattr(dl.DebugLogHandler, "_FLUSH_WAIT", 0.01)
    command_started = threading.Event()
    release_command = threading.Event()
    delivered = threading.Event()
    command_thread: list[threading.Thread] = []

    def run(_command: tuple[str, ...], **_: object) -> object:
        command_thread.append(threading.current_thread())
        command_started.set()
        assert release_command.wait(timeout=1.0)
        return type("Completed", (), {"returncode": 0, "stdout": "secret\n"})()

    class Client:
        def post(self, url: str, **_: object) -> httpx.Response:
            if url.endswith("/oidc/v1/token"):
                return httpx.Response(200, json={"access_token": "token", "expires_in": 3600})
            delivered.set()
            return httpx.Response(200)

        def close(self) -> None:
            pass

    monkeypatch.setattr(dl.subprocess, "run", run)
    monkeypatch.setattr(dl.httpx, "Client", lambda **_: Client())
    config = dl.config_from_env()
    assert config is not None
    sink = dl.ZerobusLogHandler(config, "server")
    try:
        record = logging.LogRecord("omnigent.test", logging.INFO, __file__, 1, "ready", (), None)
        sink.emit(record)

        assert command_started.wait(timeout=1.0)
        assert command_thread == [sink._thread]
        assert not delivered.is_set()
        release_command.set()
        assert delivered.wait(timeout=1.0)
    finally:
        release_command.set()
        sink.close()


def test_malformed_endpoint_disables(
    monkeypatch: pytest.MonkeyPatch, _configured_env: None
) -> None:
    monkeypatch.setenv(dl.ENDPOINT_ENV_VAR, "https://host.example.com/no-tables-segment")
    assert dl.config_from_env() is None


def test_authorization_details_splits_catalog_schema_table(_configured_env: None) -> None:
    config = dl.config_from_env()
    assert config is not None
    source = dl._TokenSource(config, client=None)  # type: ignore[arg-type]
    by_type = {
        entry["object_type"]: entry["object_full_path"]
        for entry in json.loads(source._authorization_details())
    }
    assert by_type == {
        "CATALOG": "omnigents",
        "SCHEMA": "omnigents.omnigent_daniel",
        "TABLE": _TABLE,
    }


def test_record_to_row_shape_and_coercions() -> None:
    record = logging.LogRecord(
        "omnigent.runner", logging.INFO, __file__, 10, "hello %s", ("world",), None, func="do_it"
    )
    record.event_name = "turn_started"
    record.attributes = {"model": "claude-opus-4-8", "count": 3, "skip": None}

    row = dl.record_to_row(record, source="runner")

    assert row["message"] == "hello world"
    assert row["source"] == "runner"
    assert row["event_name"] == "turn_started"
    assert row["app_version"] == dl.VERSION
    # TIMESTAMP column wants epoch microseconds as an integer, not an ISO string.
    assert isinstance(row["client_time"], int)
    assert row["client_time"] == int(record.created * 1_000_000)
    # MAP<STRING,STRING>: values coerced to str, null values dropped.
    assert row["attributes"] == {"model": "claude-opus-4-8", "count": "3"}
    assert set(row) == {
        "session_id",
        "turn_id",
        "source",
        "event_name",
        "level",
        "message",
        "client_time",
        "hostname",
        "logger_name",
        "func_name",
        "app_version",
        "stack_trace",
        "attributes",
        "log_id",
        "user_id",
        "workspace_id",
        "app_name",
    }


def test_record_to_row_makes_its_id_without_os_randomness(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``os.urandom`` gives up the interpreter lock, which stalls a busy server's event loop."""
    record = logging.LogRecord("omnigent.server", logging.INFO, __file__, 10, "hello", (), None)

    def refuse(size: int) -> bytes:
        raise AssertionError(f"record_to_row read {size} bytes of os randomness")

    monkeypatch.setattr(os, "urandom", refuse)
    first = dl.record_to_row(record, source="server")["log_id"]
    second = dl.record_to_row(record, source="server")["log_id"]

    assert first != second
    assert isinstance(first, str)
    assert uuid.UUID(first).version == 4 and uuid.UUID(first).hex == first


def test_record_to_row_ids_ignore_the_shared_random_state() -> None:
    """Rows are deduplicated by id, so code that reseeds ``random`` must not repeat ids."""
    record = logging.LogRecord("omnigent.server", logging.INFO, __file__, 10, "hello", (), None)
    state = random.getstate()
    try:
        random.seed(1234)
        first = dl.record_to_row(record, source="server")["log_id"]
        random.seed(1234)
        second = dl.record_to_row(record, source="server")["log_id"]
    finally:
        random.setstate(state)

    assert first != second


@pytest.mark.skipif(not hasattr(os, "fork"), reason="needs os.fork")
def test_a_forked_child_does_not_repeat_its_parents_row_ids() -> None:
    record = logging.LogRecord("omnigent.runner", logging.INFO, __file__, 10, "hello", (), None)
    read_fd, write_fd = os.pipe()
    child = os.fork()
    if child == 0:
        try:
            os.write(write_fd, str(dl.record_to_row(record, source="runner")["log_id"]).encode())
        finally:
            os._exit(0)
    os.close(write_fd)
    os.waitpid(child, 0)
    with os.fdopen(read_fd) as pipe:
        child_id = pipe.read()

    # Without a reseed in the child, both draw this id from the state they shared.
    assert child_id
    assert child_id != dl.record_to_row(record, source="runner")["log_id"]


@pytest.mark.parametrize("captured_stack", [False, True])
def test_record_to_row_redacts_token_like_text_fields(captured_stack: bool) -> None:
    secret = "aB3" + "xY7" * 12
    try:
        raise ValueError(f"credential={secret}")
    except ValueError:
        import sys

        record = logging.LogRecord(
            "omnigent.runner",
            logging.ERROR,
            __file__,
            10,
            "request failed: %s",
            (secret,),
            sys.exc_info(),
            func="do_it",
        )
    record.attributes = {"upstream_response": secret, "attempt": 3}
    if captured_stack:
        record.exc_info = None
        record.captured_stack_trace = f'File "{secret}.py", line 1, in blocking_call'

    row = dl.record_to_row(record, source="runner")

    attributes = row["attributes"]
    assert isinstance(attributes, dict)
    assert secret not in str(row["message"])
    assert secret not in str(row["stack_trace"])
    assert secret not in attributes["upstream_response"]
    assert attributes["attempt"] == "3"
    assert "[REDACTED]" in str(row)
    if captured_stack:
        assert "blocking_call" in str(row["stack_trace"])
        assert "[REDACTED]" in str(row["stack_trace"])


def test_record_to_row_reads_session_id_from_extra(monkeypatch: pytest.MonkeyPatch) -> None:
    # session_id is passed explicitly at the callsite via extra= and read off
    # the record. There is deliberately no ambient request-scoped fallback; an
    # explicit id also wins over the runner-primary env fallback.
    monkeypatch.setenv(dl.PRIMARY_SESSION_ID_ENV_VAR, "conv_primary")
    record = logging.LogRecord(
        "omnigent.runner", logging.INFO, __file__, 1, "hi", (), None, func="f"
    )
    record.session_id = "conv_row"
    row = dl.record_to_row(record, source="runner")
    assert row["session_id"] == "conv_row"


def test_record_to_row_session_id_falls_back_to_primary_on_runner(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # On a runner the primary-session env is set, so an unthreaded log is
    # attributed to the primary (parent) conversation. A co-located subagent's
    # unthreaded log can be mis-attributed to the parent — an accepted trade-off.
    monkeypatch.setenv(dl.PRIMARY_SESSION_ID_ENV_VAR, "conv_primary")
    record = logging.LogRecord("omnigent.runner", logging.INFO, __file__, 1, "hi", (), None)
    assert dl.record_to_row(record, source="runner")["session_id"] == "conv_primary"


def test_record_to_row_null_correlation_without_extra() -> None:
    # The server never sets the primary-session env (the _clear_env fixture
    # mirrors that), so an unthreaded server log stays null rather than
    # borrowing another concurrent request's id — the deliberate no-ambient-
    # fallback property.
    record = logging.LogRecord("omnigent", logging.INFO, __file__, 1, "hi", (), None)
    row = dl.record_to_row(record, source="server")
    assert row["session_id"] is None
    assert row["turn_id"] is None


def test_record_to_row_without_event_or_attributes() -> None:
    record = logging.LogRecord("omnigent", logging.DEBUG, __file__, 1, "freeform", (), None)
    row = dl.record_to_row(record, source="host")
    assert row["event_name"] is None
    assert row["attributes"] == {}


async def test_log_attributes_follow_task_and_thread_without_leaking() -> None:
    record = logging.makeLogRecord({"msg": "ordinary lifecycle log"})

    async def read(task_id: str) -> dict:
        with dl.log_attributes_scope(task_id=task_id, run_id="outer"):
            with dl.log_attributes_scope(run_id="inner"):
                row = await asyncio.to_thread(dl.record_to_row, record, "server")
                assert row["attributes"] == {"task_id": task_id, "run_id": "inner"}
            return dl.record_to_row(record, "server")

    rows = await asyncio.gather(read("first"), read("second"))
    assert [row["attributes"] for row in rows] == [
        {"task_id": "first", "run_id": "outer"},
        {"task_id": "second", "run_id": "outer"},
    ]
    assert dl.record_to_row(record, "server")["attributes"] == {}
    record.attributes = {"run_id": "explicit", "secret": "Bearer test-secret-token"}
    with dl.log_attributes_scope(run_id="ambient", token="Bearer ambient-secret-token"):
        attributes = dl.record_to_row(record, "server")["attributes"]
    assert attributes["run_id"] == "explicit"
    assert "test-secret-token" not in attributes["secret"]
    assert "ambient-secret-token" not in attributes["token"]


def test_record_to_row_captures_stack_trace() -> None:
    try:
        raise ValueError("boom")
    except ValueError:
        import sys

        record = logging.LogRecord(
            "omnigent", logging.ERROR, __file__, 1, "failed", (), sys.exc_info()
        )
    row = dl.record_to_row(record, source="server")
    assert "ValueError: boom" in (row["stack_trace"] or "")
    assert row["attributes"]["exception_type"] == "ValueError"
    assert "exception_cause_type" not in row["attributes"]


def test_record_to_row_auto_attributes_logged_exception() -> None:
    """A record with exc_info gets error_category/error_impact derived from the
    exception, so every exc_info=… log site is covered without per-site edits.

    An arbitrary exception is UNKNOWN on both axes (no guessed owner); the sink
    does not need the callsite to have classified it.
    """
    import sys

    try:
        try:
            raise TimeoutError("private upstream URL")
        except TimeoutError as cause:
            raise RuntimeError("private launch configuration") from cause
    except RuntimeError:
        record = logging.LogRecord(
            "omnigent", logging.ERROR, __file__, 1, "failed", (), sys.exc_info()
        )
    attrs = dl.record_to_row(record, source="server")["attributes"]
    assert attrs == {
        "error_category": "unknown",
        "error_impact": "unknown",
        "exception_type": "RuntimeError",
        "exception_cause_type": "TimeoutError",
    }


def test_record_to_row_auto_attributes_omnigent_error_from_its_axes() -> None:
    """An OmnigentError logged via exc_info carries its own code-derived axes."""
    import sys

    from omnigent.errors import ErrorCode, OmnigentError

    try:
        raise OmnigentError("gone", code=ErrorCode.RUNNER_UNAVAILABLE)
    except OmnigentError:
        record = logging.LogRecord(
            "omnigent", logging.ERROR, __file__, 1, "failed", (), sys.exc_info()
        )
    attrs = dl.record_to_row(record, source="server")["attributes"]
    # runner_unavailable is config-owned and self-healing.
    assert attrs["error_category"] == "config"
    assert attrs["error_impact"] == "transient"


def test_record_to_row_explicit_attributes_win_over_derived() -> None:
    """An explicit error_category/error_impact on the record is never overwritten
    by the exception-derived fallback."""
    import sys

    try:
        raise ValueError("boom")
    except ValueError:
        record = logging.LogRecord(
            "omnigent", logging.ERROR, __file__, 1, "failed", (), sys.exc_info()
        )
    record.attributes = {
        "error_category": "server",
        "error_impact": "blocking",
        "exception_type": "ExplicitFailure",
        "exception_cause_type": "ExplicitCause",
    }
    attrs = dl.record_to_row(record, source="server")["attributes"]
    assert attrs == record.attributes


def test_phase_scope_stamps_error_phase_on_logged_exception() -> None:
    """An error logged inside a phase_scope inherits where it failed, even when
    the exception carries no error code."""
    import sys

    from omnigent.errors import ErrorPhase

    with dl.phase_scope(ErrorPhase.HARNESS_STARTUP):
        try:
            raise ValueError("spawn blew up")
        except ValueError:
            record = logging.LogRecord(
                "omnigent", logging.ERROR, __file__, 1, "failed", (), sys.exc_info()
            )
        attrs = dl.record_to_row(record, source="runner")["attributes"]
    assert attrs["error_phase"] == "harness_startup"
    # And the arbitrary exception still auto-attributes category/impact.
    assert attrs["error_category"] == "unknown"


def test_coded_error_phase_wins_over_ambient_scope() -> None:
    """A coded OmnigentError's own (concrete) phase beats the ambient scope, so
    a harness_not_configured raised during a runner-launch scope still reads
    harness_setup (the useful, semantic location)."""
    import sys

    from omnigent.errors import ErrorCode, ErrorPhase, OmnigentError

    with dl.phase_scope(ErrorPhase.RUNNER_LAUNCH):
        try:
            raise OmnigentError("no harness", code=ErrorCode.HARNESS_NOT_CONFIGURED)
        except OmnigentError:
            record = logging.LogRecord(
                "omnigent", logging.ERROR, __file__, 1, "failed", (), sys.exc_info()
            )
        attrs = dl.record_to_row(record, source="server")["attributes"]
    assert attrs["error_phase"] == "harness_setup"


def test_no_phase_when_no_code_and_no_scope() -> None:
    """Outside any scope, an uncoded exception gets no error_phase (we don't
    guess a location)."""
    import sys

    try:
        raise ValueError("boom")
    except ValueError:
        record = logging.LogRecord(
            "omnigent", logging.ERROR, __file__, 1, "failed", (), sys.exc_info()
        )
    attrs = dl.record_to_row(record, source="server")["attributes"]
    assert "error_phase" not in attrs


def test_benign_row_in_phase_scope_is_not_stamped() -> None:
    """A non-error log line inside a phase_scope must NOT inherit error_phase.

    phase_scope wraps the whole turn loop, so benign INFO/DEBUG telemetry (and
    high-volume SSE-event rows) flow through here. Stamping them would pollute
    the error_phase column, so only rows that are actually errors (an exception,
    or an explicit category/impact) get located.
    """
    from omnigent.errors import ErrorPhase

    with dl.phase_scope(ErrorPhase.TURN):
        info = logging.LogRecord("omnigent.runtime.x", logging.INFO, __file__, 1, "hi", (), None)
        info_attrs = dl.record_to_row(info, source="runner")["attributes"]
        # A bare WARNING with no exception and no explicit error attrs is not an
        # error row either; it stays clean.
        warn = logging.LogRecord(
            "omnigent.runtime.x", logging.WARNING, __file__, 1, "hm", (), None
        )
        warn_attrs = dl.record_to_row(warn, source="runner")["attributes"]
    assert "error_phase" not in info_attrs
    assert "error_category" not in info_attrs
    assert "error_phase" not in warn_attrs


def test_debug_event_builds_extra() -> None:
    assert dl.debug_event("evt", a=1, b="x") == {
        "event_name": "evt",
        "attributes": {"a": 1, "b": "x"},
    }


def test_debug_event_includes_explicit_correlation() -> None:
    extra = dl.debug_event("evt", session_id="conv_1", turn_id="turn_1", a=1)
    assert extra == {
        "event_name": "evt",
        "attributes": {"a": 1},
        "session_id": "conv_1",
        "turn_id": "turn_1",
    }


def test_debug_event_includes_explicit_user_id() -> None:
    assert dl.debug_event("evt", user_id="u@x") == {
        "event_name": "evt",
        "attributes": {},
        "user_id": "u@x",
    }
    assert "user_id" not in dl.debug_event("evt")


def test_record_to_row_prefers_explicit_user_id(monkeypatch: pytest.MonkeyPatch) -> None:
    # An explicit record.user_id wins over both ambient fallbacks.
    monkeypatch.setenv(dl.USER_ID_ENV_VAR, "env@x")
    record = logging.LogRecord("omnigent", logging.INFO, __file__, 1, "hi", (), None)
    record.user_id = "explicit@x"
    with dl.current_user_id_scope("ctx@x"):
        row = dl.record_to_row(record, source="server")
    assert row["user_id"] == "explicit@x"


def test_record_to_row_falls_back_to_context_var() -> None:
    # No explicit user_id -> the request-scoped ContextVar (server), and only
    # inside the scope.
    record = logging.LogRecord("omnigent", logging.INFO, __file__, 1, "hi", (), None)
    with dl.current_user_id_scope("ctx@x"):
        assert dl.record_to_row(record, source="server")["user_id"] == "ctx@x"
    assert dl.record_to_row(record, source="server")["user_id"] is None


def test_record_to_row_session_id_falls_back_to_ambient_scope() -> None:
    # The server middleware binds an ambient session id for a session-scoped
    # request; unthreaded records inherit it, and only inside the scope.
    record = logging.LogRecord("omnigent", logging.INFO, __file__, 1, "hi", (), None)
    with dl.current_session_id_scope("conv_ambient"):
        assert dl.record_to_row(record, source="server")["session_id"] == "conv_ambient"
    assert dl.record_to_row(record, source="server")["session_id"] is None


def test_record_to_row_prefers_explicit_session_id_over_ambient() -> None:
    # An explicit record.session_id wins over the ambient request-scoped value.
    record = logging.LogRecord("omnigent", logging.INFO, __file__, 1, "hi", (), None)
    record.session_id = "conv_explicit"
    with dl.current_session_id_scope("conv_ambient"):
        assert dl.record_to_row(record, source="server")["session_id"] == "conv_explicit"


def test_record_to_row_session_ambient_beats_primary_but_explicit_wins(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Priority on a runner: explicit extra > ambient scope > primary-session env.
    monkeypatch.setenv(dl.PRIMARY_SESSION_ID_ENV_VAR, "conv_primary")
    record = logging.LogRecord("omnigent", logging.INFO, __file__, 1, "hi", (), None)
    with dl.current_session_id_scope("conv_ambient"):
        assert dl.record_to_row(record, source="runner")["session_id"] == "conv_ambient"
    assert dl.record_to_row(record, source="runner")["session_id"] == "conv_primary"


def test_request_audit_attrs_accumulate_and_reset() -> None:
    # Outside a request (no bag) add_audit_attrs is a no-op and the current
    # attrs are empty.
    assert dl.current_request_audit_attrs() == {}
    dl.add_audit_attrs(event_type="message")
    assert dl.current_request_audit_attrs() == {}
    # After a per-request reset, handlers accumulate attrs (coerced to str,
    # None dropped) that the middleware later reads.
    dl.reset_request_audit_attrs()
    dl.add_audit_attrs(event_type="message", item_id="it_1", ignored=None)
    dl.add_audit_attrs(count=3)
    assert dl.current_request_audit_attrs() == {
        "event_type": "message",
        "item_id": "it_1",
        "count": "3",
    }


def test_mark_request_audit_suppressed_sets_reserved_flag() -> None:
    # Inside a request it sets the reserved _suppress key the middleware reads
    # to skip the envelope end-event.
    dl.reset_request_audit_attrs()
    assert "_suppress" not in dl.current_request_audit_attrs()
    dl.mark_request_audit_suppressed()
    assert dl.current_request_audit_attrs()["_suppress"] == "1"


def test_current_session_id_scope_resets() -> None:
    assert dl.current_session_id() is None
    dl.set_current_session_id("outer")
    try:
        with dl.current_session_id_scope("inner"):
            assert dl.current_session_id() == "inner"
        assert dl.current_session_id() == "outer"
    finally:
        dl.set_current_session_id(None)


def test_record_to_row_falls_back_to_env(monkeypatch: pytest.MonkeyPatch) -> None:
    # No explicit user_id and no ContextVar -> the process-constant env (runner/host).
    monkeypatch.setenv(dl.USER_ID_ENV_VAR, "env@x")
    record = logging.LogRecord("omnigent.runner", logging.INFO, __file__, 1, "hi", (), None)
    assert dl.record_to_row(record, source="runner")["user_id"] == "env@x"


def test_current_user_id_priority(monkeypatch: pytest.MonkeyPatch) -> None:
    assert dl.current_user_id() is None
    monkeypatch.setenv(dl.USER_ID_ENV_VAR, "env@x")
    assert dl.current_user_id() == "env@x"
    with dl.current_user_id_scope("ctx@x"):
        assert dl.current_user_id() == "ctx@x"  # ContextVar beats env
    assert dl.current_user_id() == "env@x"
    # Empty values normalize to None and don't mask the lower-priority source.
    with dl.current_user_id_scope(""):
        assert dl.current_user_id() == "env@x"
    monkeypatch.setenv(dl.USER_ID_ENV_VAR, "")
    assert dl.current_user_id() is None


def test_current_user_id_scope_resets() -> None:
    with dl.current_user_id_scope("outer@x"):
        assert dl.current_user_id() == "outer@x"
        with dl.current_user_id_scope("inner@x"):
            assert dl.current_user_id() == "inner@x"
        assert dl.current_user_id() == "outer@x"
    assert dl.current_user_id() is None


def test_emit_revives_closed_uploader(_configured_env: None) -> None:
    # dictConfig() (uvicorn) calls logging.shutdown() → close() on the handler,
    # and os.fork() (the zygote) kills the thread — both leave it attached to
    # root. A subsequent emit must revive it so records keep getting delivered
    # instead of queuing forever.
    config = dl.config_from_env()
    assert config is not None
    sink = dl.ZerobusLogHandler(config, "server")
    try:
        first_thread = sink._thread
        assert first_thread.is_alive()
        # Simulate dictConfig's close() of the handler.
        sink.close()
        assert sink._closed
        assert not first_thread.is_alive()
        # Rows held by the old worker (or a fork's parent) must not carry over.
        sink._held_rows = ({"message": "parent"},)
        sink._mint_retry_at = sink._mint_backoff_s = 60.0
        # A subsequent record revives the worker (fresh thread) and enqueues.
        record = logging.LogRecord("omnigent.x", logging.INFO, __file__, 1, "hi", (), None)
        sink.emit(record)
        assert not sink._closed
        assert sink._thread is not first_thread
        assert sink._thread.is_alive()
        assert (sink._held_rows, sink._mint_retry_at, sink._mint_backoff_s) == ((), 0.0, 0.0)
    finally:
        sink.close()


def test_custom_send_receives_prepared_rows_without_zerobus_config(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(dl.DebugLogHandler, "_FLUSH_WAIT", 0.01)
    batches: list[list[dl.DebugLogRow]] = []
    delivered = threading.Event()

    def send(batch: list[dl.DebugLogRow]) -> None:
        batches.append(batch)
        delivered.set()

    sink = dl.DebugLogHandler("integration", send)
    try:
        record = logging.LogRecord(
            "integration.logger",
            logging.INFO,
            __file__,
            1,
            "hello %s",
            ("world",),
            None,
        )
        sink.emit(record)

        assert delivered.wait(timeout=1.0)
        assert len(batches) == 1
        assert len(batches[0]) == 1
        assert batches[0][0]["source"] == "integration"
        assert batches[0][0]["message"] == "hello world"
    finally:
        sink.close()


def test_ignored_loggers_are_dropped() -> None:
    # httpx/httpcore records are chatty HTTP-client noise and must be dropped;
    # everything else is kept.
    assert dl._is_ignored_logger("httpx")
    assert dl._is_ignored_logger("httpx._client")
    assert dl._is_ignored_logger("httpcore.connection")
    assert not dl._is_ignored_logger("omnigent.server.routes.sessions")
    assert not dl._is_ignored_logger("runner.native")


def test_attach_is_noop_when_disabled() -> None:
    target = logging.getLogger("test.debug_logging.disabled")
    target.handlers.clear()
    dl.attach_debug_log_sink([target], source="runner", level=logging.INFO)
    assert not any(isinstance(h, dl.ZerobusLogHandler) for h in target.handlers)


def test_attach_uses_custom_send_without_zerobus_config(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(dl.DebugLogHandler, "_FLUSH_WAIT", 0.01)
    monkeypatch.setattr(dl, "_active_sink", None)
    target = logging.getLogger("test.debug_logging.custom")
    target.handlers.clear()
    target.setLevel(logging.INFO)
    batches: list[list[dl.DebugLogRow]] = []
    delivered = threading.Event()

    def send(batch: list[dl.DebugLogRow]) -> None:
        batches.append(batch)
        delivered.set()

    dl.attach_debug_log_sink(
        [target],
        source="custom",
        level=logging.INFO,
        send=send,
    )
    sink = dl._active_sink
    assert sink is not None
    assert type(sink) is dl.DebugLogHandler
    try:
        target.info("custom delivery")
        assert delivered.wait(timeout=1.0)
        assert batches[0][0]["message"] == "custom delivery"
        # The audit-event logger is wired sink-only and non-propagating, so
        # request audit rows reach the table but never the on-disk/stderr logs.
        audit_logger = dl.audit_event_logger()
        assert audit_logger.propagate is False
        assert sink in audit_logger.handlers
    finally:
        target.removeHandler(sink)
        dl.sse_event_logger().removeHandler(sink)
        dl.audit_event_logger().removeHandler(sink)
        sink.close()


def test_runner_primary_session_id(monkeypatch: pytest.MonkeyPatch) -> None:
    # The host sets this when it spawns a runner for a session; runner-level
    # callsites read it as the best-available attribution. Unset/empty is None.
    monkeypatch.delenv(dl.PRIMARY_SESSION_ID_ENV_VAR, raising=False)
    assert dl.runner_primary_session_id() is None
    monkeypatch.setenv(dl.PRIMARY_SESSION_ID_ENV_VAR, "conv_primary")
    assert dl.runner_primary_session_id() == "conv_primary"
    monkeypatch.setenv(dl.PRIMARY_SESSION_ID_ENV_VAR, "")
    assert dl.runner_primary_session_id() is None


def test_close_does_not_revive_while_old_worker_is_in_flight(
    _configured_env: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    gate = threading.Event()
    client = _FakeZerobus([httpx.ConnectError("offline"), 200], insert_gate=gate)
    sink, logger = _live_zerobus_sink(monkeypatch, client)
    old_thread = sink._thread
    try:
        logger.info("in flight")
        assert client.in_insert.wait(timeout=2)
        sink.close(timeout=0.1)
        assert old_thread.is_alive()
        logger.info("late during close")
        assert sink._thread is old_thread
        assert sink._drain_deadline is not None
        gate.set()  # the old insert fails after its shutdown deadline
        old_thread.join(timeout=2)
        assert not old_thread.is_alive()
        assert client.inserts == 1  # no retry after the deadline
        logger.info("after worker stopped")  # non-terminal reconfiguration can revive
        assert sink._thread is not old_thread
        for _ in range(100):
            if client.inserts == 2:
                break
            time.sleep(0.01)
        assert client.inserted == ["after worker stopped"]
    finally:
        gate.set()
        logger.removeHandler(sink)
        sink.shutdown()


def test_shutdown_never_revives_after_worker_stops(monkeypatch: pytest.MonkeyPatch) -> None:
    delivered: list[str] = []
    sink = dl.DebugLogHandler(
        "runner", lambda batch: delivered.extend(str(r["message"]) for r in batch)
    )
    monkeypatch.setattr(dl, "_active_sink", sink)
    old_thread = sink._thread
    dl.close_debug_log_sink(timeout=1)
    assert not old_thread.is_alive()
    sink.emit(logging.LogRecord("test.shutdown", logging.INFO, __file__, 1, "late", (), None))
    assert sink._thread is old_thread
    assert delivered == []


def test_close_waits_for_emit_before_stopping_worker(monkeypatch: pytest.MonkeyPatch) -> None:
    delivered: list[str] = []
    sink = dl.DebugLogHandler(
        "runner", lambda batch: delivered.extend(str(r["message"]) for r in batch)
    )
    entered, release = threading.Event(), threading.Event()
    original = dl._capture_row

    def paused_capture_row(record: logging.LogRecord, source: str) -> dl.DebugLogRow:
        entered.set()
        assert release.wait(timeout=2)
        return original(record, source)

    monkeypatch.setattr(dl, "_capture_row", paused_capture_row)
    record = logging.LogRecord("test.close", logging.INFO, __file__, 1, "row", (), None)
    emit = threading.Thread(target=lambda: sink.emit(record))
    close = threading.Thread(target=lambda: sink.close(timeout=1))
    try:
        emit.start()
        assert entered.wait(timeout=2)
        close.start()
        release.set()
        emit.join(timeout=2)
        close.join(timeout=2)
        assert not emit.is_alive() and not close.is_alive()
        assert delivered == ["row"]
        assert not sink._thread.is_alive()
    finally:
        release.set()
        emit.join(timeout=2)
        if close.ident is not None:
            close.join(timeout=2)
        sink.shutdown()


def test_attach_suppresses_handler_init_failure(
    _configured_env: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Handler construction (httpx client, uploader thread, probe timer) failing
    # must not break configure_process_logging(), per the module's best-effort
    # contract — attach swallows it and stays disabled.
    monkeypatch.setattr(dl, "_active_sink", None)

    def _boom(config: dl.DebugLogConfig, source: str) -> dl.ZerobusLogHandler:
        raise RuntimeError("handler init failed")

    monkeypatch.setattr(dl, "ZerobusLogHandler", _boom)
    target = logging.getLogger("test.debug_logging.initfail")
    target.handlers.clear()
    dl.attach_debug_log_sink([target], source="server", level=logging.INFO)
    assert target.handlers == []
    assert dl._active_sink is None


# ── origin workspace_id / app_name resolution ───────────────────────────────


def test_parse_app_host_basic() -> None:
    assert dl._parse_databricks_app_host(
        "https://omnigents-3272836215725701.aws.databricksapps.com/c/abc123"
    ) == ("omnigents", "3272836215725701")


def test_parse_app_host_hyphenated_app_name() -> None:
    # The app name may contain hyphens; only the final numeric segment is the
    # workspace id, so the split must be on the LAST hyphen.
    assert dl._parse_databricks_app_host(
        "https://my-cool-app-3272836215725701.aws.databricksapps.com"
    ) == ("my-cool-app", "3272836215725701")


def test_parse_app_host_non_apps_urls_yield_nothing() -> None:
    # Managed service (dbc-<hash> host), localhost, a custom domain, and empty
    # input carry no parseable Databricks Apps identity.
    assert dl._parse_databricks_app_host(
        "https://dbc-12345678-abcd.cloud.databricks.com/omnigent"
    ) == (None, None)
    assert dl._parse_databricks_app_host("http://localhost:8000") == (None, None)
    assert dl._parse_databricks_app_host("https://omnigent.example.com") == (None, None)
    assert dl._parse_databricks_app_host(None) == (None, None)
    assert dl._parse_databricks_app_host("") == (None, None)


def test_parse_app_host_rejects_malformed_labels() -> None:
    # A databricksapps host with no hyphen, or a non-numeric final segment, is
    # not a valid <app_name>-<workspace_id> label.
    assert dl._parse_databricks_app_host("https://noworkspaceid.aws.databricksapps.com") == (
        None,
        None,
    )
    assert dl._parse_databricks_app_host("https://app-notanumber.aws.databricksapps.com") == (
        None,
        None,
    )


def test_process_identity_from_databricks_env(monkeypatch: pytest.MonkeyPatch) -> None:
    # Databricks App: the platform-injected env is authoritative.
    monkeypatch.setenv(dl.ORIGIN_WORKSPACE_ID_ENV_VAR, "111222333")
    monkeypatch.setenv(dl.APP_NAME_ENV_VAR, "omnigents")
    assert dl._process_identity() == ("111222333", "omnigents")


def test_process_identity_from_server_url(monkeypatch: pytest.MonkeyPatch) -> None:
    # Runner/host connected to a Databricks App: both parsed from the server URL.
    monkeypatch.setenv(
        dl.SERVER_URL_ENV_VAR, "https://omnigents-3272836215725701.aws.databricksapps.com"
    )
    assert dl._process_identity() == ("3272836215725701", "omnigents")


def test_process_identity_env_beats_url(monkeypatch: pytest.MonkeyPatch) -> None:
    # Explicit DATABRICKS_* env wins over a (possibly divergent) URL parse.
    monkeypatch.setenv(dl.ORIGIN_WORKSPACE_ID_ENV_VAR, "999")
    monkeypatch.setenv(dl.APP_NAME_ENV_VAR, "envapp")
    monkeypatch.setenv(dl.SERVER_URL_ENV_VAR, "https://urlapp-111.aws.databricksapps.com")
    assert dl._process_identity() == ("999", "envapp")


def test_process_identity_managed_service_is_none(monkeypatch: pytest.MonkeyPatch) -> None:
    # Managed service: no DATABRICKS_* env and the server URL is a dbc-<hash> host,
    # not an Apps URL. Identity arrives per-record, so the process constant is empty.
    monkeypatch.setenv(
        dl.SERVER_URL_ENV_VAR, "https://dbc-12345678-abcd.cloud.databricks.com/omnigent"
    )
    assert dl._process_identity() == (None, None)


def test_process_identity_unset_is_none() -> None:
    # OSS / local: nothing set anywhere.
    assert dl._process_identity() == (None, None)


_HOSTED_API = "https://example.databricks.com/api/2.0/omnigent"


@pytest.fixture
def _data_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path))
    return tmp_path


def _fail_get(url: str, **kwargs: object) -> httpx.Response:
    raise AssertionError(f"unexpected probe of {url}")


def test_publish_origin_identity_probes_without_changing_auth_state(
    _data_dir: Path, origin_identity_probe: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    # An unauthenticated header can attribute logs but cannot update login state.
    from omnigent.cli_auth import load_databricks_org_id

    calls: list[str] = []

    def fake_get(url: str, **kwargs: object) -> httpx.Response:
        calls.append(url)
        return httpx.Response(401, headers={"x-databricks-org-id": "123456"})

    monkeypatch.setattr(httpx, "get", fake_get)

    assert dl.publish_origin_identity(_HOSTED_API) == "123456"
    assert calls == [f"{_HOSTED_API}/v1/me"]
    assert dl._process_identity()[0] == "123456"
    assert load_databricks_org_id(_HOSTED_API) is None
    assert not (_data_dir / "auth_tokens.json").exists()

    monkeypatch.setattr(httpx, "get", _fail_get)
    assert dl.publish_origin_identity(_HOSTED_API) == "123456"


def test_publish_origin_identity_prefers_url_selector(
    _data_dir: Path, origin_identity_probe: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(httpx, "get", _fail_get)
    assert dl.publish_origin_identity(f"{_HOSTED_API}?o=123") == "123"
    assert dl._process_identity()[0] == "123"


def test_publish_origin_identity_skips_non_workspace_servers(
    _data_dir: Path, origin_identity_probe: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(httpx, "get", _fail_get)
    assert dl.publish_origin_identity("http://127.0.0.1:6767") is None
    assert dl.publish_origin_identity("https://omnigents-1.aws.databricksapps.com") is None
    assert dl._process_identity() == (None, None)


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(401),
        httpx.Response(401, headers={"x-databricks-org-id": "not-an-id"}),
    ],
)
def test_publish_origin_identity_ignores_missing_or_malformed_header(
    _data_dir: Path,
    origin_identity_probe: None,
    monkeypatch: pytest.MonkeyPatch,
    response: httpx.Response,
) -> None:
    monkeypatch.setattr(httpx, "get", lambda url, **kwargs: response)
    assert dl.publish_origin_identity(_HOSTED_API) is None
    assert dl._process_identity()[0] is None


def test_publish_origin_identity_probes_unreachable_server_once(
    _data_dir: Path, origin_identity_probe: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[str] = []

    def unreachable(url: str, **kwargs: object) -> httpx.Response:
        calls.append(url)
        raise httpx.ConnectError("unreachable")

    monkeypatch.setattr(httpx, "get", unreachable)
    assert dl.publish_origin_identity(_HOSTED_API) is None
    assert dl.publish_origin_identity(_HOSTED_API) is None
    assert len(calls) == 1


def test_record_to_row_prefers_record_workspace_id(monkeypatch: pytest.MonkeyPatch) -> None:
    # The managed service stamps record.workspace_id per request; it wins over
    # the process-constant fallback.
    monkeypatch.setenv(dl.ORIGIN_WORKSPACE_ID_ENV_VAR, "process999")
    record = logging.LogRecord("omnigent.server", logging.INFO, __file__, 1, "hi", (), None)
    record.workspace_id = "perrequest111"
    assert dl.record_to_row(record, source="server")["workspace_id"] == "perrequest111"


def test_record_to_row_blank_record_workspace_id_falls_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Outside a request the managed filter sets record.workspace_id = "" — an
    # empty value must fall through to the process constant, not win.
    monkeypatch.setenv(dl.ORIGIN_WORKSPACE_ID_ENV_VAR, "process999")
    record = logging.LogRecord("omnigent.server", logging.INFO, __file__, 1, "hi", (), None)
    record.workspace_id = ""
    assert dl.record_to_row(record, source="server")["workspace_id"] == "process999"


def test_record_to_row_origin_from_env(monkeypatch: pytest.MonkeyPatch) -> None:
    # Databricks App: both columns come from the process constant when the record
    # carries none.
    monkeypatch.setenv(dl.ORIGIN_WORKSPACE_ID_ENV_VAR, "3272836215725701")
    monkeypatch.setenv(dl.APP_NAME_ENV_VAR, "omnigents")
    record = logging.LogRecord("omnigent.server", logging.INFO, __file__, 1, "hi", (), None)
    row = dl.record_to_row(record, source="server")
    assert row["workspace_id"] == "3272836215725701"
    assert row["app_name"] == "omnigents"


def test_record_to_row_app_name_null_on_managed() -> None:
    # Managed service: workspace_id arrives per-record, but there is no per-request
    # app_name and no process constant, so app_name is null.
    record = logging.LogRecord("omnigent.server", logging.INFO, __file__, 1, "hi", (), None)
    record.workspace_id = "3272836215725701"
    row = dl.record_to_row(record, source="server")
    assert row["workspace_id"] == "3272836215725701"
    assert row["app_name"] is None


def test_record_to_row_origin_columns_null_on_oss() -> None:
    # OSS / local: nothing set anywhere → both columns null.
    record = logging.LogRecord("omnigent", logging.INFO, __file__, 1, "hi", (), None)
    row = dl.record_to_row(record, source="host")
    assert row["workspace_id"] is None
    assert row["app_name"] is None


# ── SSE-event file sink (OMNIGENT_SSE_LOG_TO_FILE) ───────────────────────────


@pytest.fixture
def _reset_sse_file_sink() -> Iterator[None]:
    """Detach the SSE file sink and reset its process-wide state around a test."""
    yield
    sse_logger = logging.getLogger(dl.SSE_LOGGER_NAME)
    for handler in list(sse_logger.handlers):
        if isinstance(handler, dl.SseFileHandler):
            sse_logger.removeHandler(handler)
            handler.close()
    dl._sse_file_handler = None


def _emit_sse(event: str, *, session_id: str, level: int = logging.INFO, **attrs: object) -> None:
    """Emit one record the way session_stream._log_sse_event does."""
    extra = dl.debug_event(event, session_id=session_id)
    extra["attributes"] = dict(attrs)
    dl.sse_event_logger().log(level, "sse %s", event, extra=extra)


def _flush_sse_sink() -> None:
    """Block until the async writer has persisted everything queued so far.

    Writes happen on a daemon thread, so tests flush before reading the files or
    inspecting the fd cache.
    """
    handler = dl._sse_file_handler
    if handler is not None:
        handler.flush()


def _sse_dir(data_dir: Path, source: str = "server") -> Path:
    """The per-source SSE log directory under a test data dir (``logs/<source>``)."""
    return data_dir / "logs" / source


def test_sse_file_sink_noop_without_env(_reset_sse_file_sink: None) -> None:
    dl.attach_sse_file_sink(source="server", level=logging.INFO)
    assert not dl.sse_file_sink_enabled()


@pytest.mark.parametrize("value", ["0", "false", "off", "no", ""])
def test_sse_file_sink_noop_when_falsy(
    value: str, monkeypatch: pytest.MonkeyPatch, _reset_sse_file_sink: None
) -> None:
    monkeypatch.setenv(dl.SSE_LOG_TO_FILE_ENV_VAR, value)
    dl.attach_sse_file_sink(source="server", level=logging.INFO)
    assert not dl.sse_file_sink_enabled()


def test_sse_file_sink_writes_per_session_safe_subset(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, _reset_sse_file_sink: None
) -> None:
    monkeypatch.setenv(dl.SSE_LOG_TO_FILE_ENV_VAR, "1")
    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path))
    dl.attach_sse_file_sink(source="server", level=logging.INFO)
    assert dl.sse_file_sink_enabled()

    _emit_sse("response.completed", session_id="conv_1", response_id="resp_1", sequence_number=7)
    _emit_sse("response.failed", session_id="conv_1", level=logging.WARNING, error_code="timeout")
    _emit_sse("response.created", session_id="conv_2", response_id="resp_2")
    _flush_sse_sink()

    sse_dir = _sse_dir(tmp_path)
    # One file per session, named by session id, under logs/server/.
    conv1 = (sse_dir / "conv_1-sse.jsonl").read_text().splitlines()
    conv2 = (sse_dir / "conv_2-sse.jsonl").read_text().splitlines()
    assert len(conv1) == 2  # both conv_1 events; conv_2 stays in its own file
    assert len(conv2) == 1

    first = json.loads(conv1[0])
    assert first["source"] == "server"
    assert first["level"] == "INFO"
    assert first["conversation_id"] == "conv_1"
    assert first["event"] == "response.completed"
    # Safe subset preserved with native types; no content field ever written.
    assert first["attrs"] == {"response_id": "resp_1", "sequence_number": 7}
    assert "delta" not in first and "message" not in first
    assert "ts" in first
    second = json.loads(conv1[1])
    assert second["level"] == "WARNING"
    assert second["attrs"] == {"error_code": "timeout"}
    assert json.loads(conv2[0])["conversation_id"] == "conv_2"


def test_sse_file_sink_sanitizes_session_id_in_filename(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, _reset_sse_file_sink: None
) -> None:
    # A session id with path separators must not escape the log directory.
    monkeypatch.setenv(dl.SSE_LOG_TO_FILE_ENV_VAR, "yes")
    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path))
    dl.attach_sse_file_sink(source="server", level=logging.INFO)
    _emit_sse("response.completed", session_id="a/../b")
    _flush_sse_sink()
    # Every non-alnum/[-_] char (slash and dot) collapses to "_".
    assert (_sse_dir(tmp_path) / "a____b-sse.jsonl").exists()


def test_sse_file_sink_bounds_open_descriptors_and_reopens(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, _reset_sse_file_sink: None
) -> None:
    # Over the LRU cap the least-recently-used fd is closed, but its file remains
    # and a later event for that session reopens and appends (no lines lost).
    monkeypatch.setenv(dl.SSE_LOG_TO_FILE_ENV_VAR, "1")
    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(dl.SseFileHandler, "_MAX_OPEN_FILES", 2)
    dl.attach_sse_file_sink(source="server", level=logging.INFO)
    handler = dl._sse_file_handler
    assert handler is not None

    _emit_sse("response.created", session_id="conv_a")  # opens conv_a
    _emit_sse("response.created", session_id="conv_b")  # opens conv_b
    _emit_sse("response.created", session_id="conv_c")  # evicts conv_a (LRU)
    _flush_sse_sink()
    assert len(handler._fds) == 2
    assert "conv_a" not in handler._fds

    _emit_sse("response.completed", session_id="conv_a")  # reopens conv_a, appends
    _flush_sse_sink()
    conv_a = (_sse_dir(tmp_path) / "conv_a-sse.jsonl").read_text().splitlines()
    assert [json.loads(line)["event"] for line in conv_a] == [
        "response.created",
        "response.completed",
    ]


def test_sse_file_sink_preserves_per_session_order(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, _reset_sse_file_sink: None
) -> None:
    # The async writer persists a session's events in emit order (however the
    # drain loop happens to batch them) and loses none under normal load.
    monkeypatch.setenv(dl.SSE_LOG_TO_FILE_ENV_VAR, "1")
    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path))
    dl.attach_sse_file_sink(source="server", level=logging.INFO)

    for i in range(500):
        _emit_sse("response.output_text.delta", session_id="conv_x", sequence_number=i)
    _flush_sse_sink()

    lines = (_sse_dir(tmp_path) / "conv_x-sse.jsonl").read_text().splitlines()
    assert [json.loads(line)["attrs"]["sequence_number"] for line in lines] == list(range(500))


def test_sse_file_sink_is_independent_of_table_and_stops_propagation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, _reset_sse_file_sink: None
) -> None:
    # File sink on, ZeroBus table sink off: SSE logging is still enabled, and the
    # SSE logger must not propagate (so events never reach the on-disk/stderr logs).
    monkeypatch.setattr(dl, "_active_sink", None)
    monkeypatch.setenv(dl.SSE_LOG_TO_FILE_ENV_VAR, "1")
    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path))
    dl.attach_sse_file_sink(source="server", level=logging.INFO)

    assert not dl.debug_sink_enabled()
    assert dl.sse_logging_enabled()
    assert logging.getLogger(dl.SSE_LOGGER_NAME).propagate is False


def test_sse_file_sink_attach_is_idempotent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, _reset_sse_file_sink: None
) -> None:
    monkeypatch.setenv(dl.SSE_LOG_TO_FILE_ENV_VAR, "1")
    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path))
    dl.attach_sse_file_sink(source="server", level=logging.INFO)
    dl.attach_sse_file_sink(source="server", level=logging.INFO)
    sse_logger = logging.getLogger(dl.SSE_LOGGER_NAME)
    handlers = [h for h in sse_logger.handlers if isinstance(h, dl.SseFileHandler)]
    assert len(handlers) == 1


@pytest.mark.asyncio
async def test_runner_log_scope_isolates_tasks_and_threads_and_restores_context() -> None:
    import asyncio

    def row() -> dict[str, object]:
        record = logging.LogRecord("omnigent.test", logging.INFO, __file__, 1, "test", (), None)
        return dl.record_to_row(record, "server")

    async def launch(session_id: str, runner_id: str) -> dict[str, object]:
        with dl.runner_log_scope(session_id, runner_id):
            await asyncio.sleep(0)
            return await asyncio.to_thread(row)

    with dl.runner_log_scope(None, None):
        first, second = await asyncio.gather(launch("s1", "r1"), launch("s2", "r2"))
        assert first["session_id"] == "s1"
        assert first["attributes"]["runner_id"] == "r1"
        assert second["session_id"] == "s2"
        assert second["attributes"]["runner_id"] == "r2"
        assert row()["session_id"] is None
        assert "runner_id" not in row()["attributes"]


def test_runner_defaults_and_explicit_child_attribution(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(dl.RUNNER_ID_ENV_VAR, "runner_env")
    monkeypatch.setenv(dl.PRIMARY_SESSION_ID_ENV_VAR, "parent")
    record = logging.LogRecord("omnigent.test", logging.INFO, __file__, 1, "test", (), None)
    with dl.runner_log_scope(None, None):
        assert dl.record_to_row(record, "runner")["attributes"]["runner_id"] == "runner_env"
        assert "runner_id" not in dl.record_to_row(record, "host")["attributes"]
        assert dl.record_to_row(record, "host")["session_id"] is None
        assert dl.record_to_row(record, "server")["session_id"] is None
        assert "runner_id" not in dl.record_to_row(record, "server")["attributes"]
        with dl.current_session_id_scope("child"):
            assert dl.record_to_row(record, "runner")["session_id"] == "child"
        record.session_id = "explicit_child"
        record.attributes = {"runner_id": "explicit_runner", "request_id": "explicit_request"}
        assert dl.record_to_row(record, "runner")["session_id"] == "explicit_child"
        assert dl.record_to_row(record, "runner")["attributes"]["runner_id"] == "explicit_runner"


def _sink_logger(name: str, sink: dl.DebugLogHandler) -> logging.Logger:
    """Return an isolated logger that writes only to *sink*.

    :param name: Logger name, unique per test.
    :param sink: Handler under test.
    :returns: Configured logger.
    """
    logger = logging.getLogger(name)
    logger.setLevel(logging.INFO)
    logger.propagate = False
    logger.addHandler(sink)
    return logger


def test_close_drains_backlog_beyond_one_batch() -> None:
    """Shutdown sends every queued row, not just one batch, ending with the last.

    A crash row is logged last; a single-batch drain behind an in-flight upload
    would drop it once more than one batch is pending.
    """
    in_flight = threading.Event()
    release = threading.Event()
    delivered: list[str] = []

    def send(batch: list[dl.DebugLogRow]) -> None:
        if not in_flight.is_set():
            in_flight.set()
            release.wait(timeout=5.0)
        delivered.extend(str(row["message"]) for row in batch)

    sink = dl.DebugLogHandler("runner", send)
    logger = _sink_logger("test.debug_logging.backlog", sink)
    try:
        logger.info("first")
        assert in_flight.wait(timeout=5.0)
        for i in range(dl._BATCH_MAX_RECORDS + 50):
            logger.info("row %d", i)
        logger.critical("runner exiting: uncaught RuntimeError: boom")
        threading.Timer(0.1, release.set).start()
        sink.close(timeout=5.0)
    finally:
        logger.removeHandler(sink)

    assert len(delivered) == dl._BATCH_MAX_RECORDS + 52
    assert delivered[-1] == "runner exiting: uncaught RuntimeError: boom"


def test_a_row_is_redacted_on_the_sender_thread_before_it_is_sent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Redaction is most of a row's cost, so the thread that logs must not pay it."""
    long_mixed_string = "aB3" + "xY7" * 12
    redacting_threads: set[str] = set()
    redact = dl.redact_log_text

    def recording_redact(text: str) -> str:
        redacting_threads.add(threading.current_thread().name)
        return redact(text)

    monkeypatch.setattr(dl, "redact_log_text", recording_redact)
    delivered: list[dl.DebugLogRow] = []
    sink = dl.DebugLogHandler("runner", delivered.extend)
    logger = _sink_logger("test.debug_logging.redaction_thread", sink)
    try:
        logger.error(
            "request failed: %s",
            long_mixed_string,
            extra={"attributes": {"upstream_response": long_mixed_string}},
        )
        # A stack trace that isn't text can't be redacted, so the row must not be sent.
        logger.info("malformed row", extra={"captured_stack_trace": 1})
        logger.info("next row")
        sink.close(timeout=5.0)
    finally:
        logger.removeHandler(sink)

    assert redacting_threads == {"omnigent-debug-log"}
    first, last = delivered
    assert long_mixed_string not in json.dumps(first)
    assert first["message"] != "request failed: " + long_mixed_string
    assert last["message"] == "next row"
    record = logging.LogRecord("test", logging.INFO, __file__, 1, "row", (), None)
    assert set(first) == set(dl.record_to_row(record, source="runner"))


def test_rows_that_cannot_be_redacted_do_not_extend_a_batch() -> None:
    """A batch is bounded by the rows taken off the queue, whether or not they can be sent."""
    delivered: list[str] = []
    sink = dl.DebugLogHandler(
        "runner", lambda batch: delivered.extend(str(row["message"]) for row in batch)
    )
    # Stop the worker so the test drives collection itself.
    sink.close(timeout=5.0)
    malformed = logging.LogRecord("test", logging.INFO, __file__, 1, "malformed", (), None)
    malformed.captured_stack_trace = 1
    for _ in range(dl._BATCH_MAX_RECORDS + 1):
        sink._queue.put_nowait(dl._capture_row(malformed, "runner"))
    valid = logging.LogRecord("test", logging.INFO, __file__, 1, "valid", (), None)
    sink._queue.put_nowait(dl._capture_row(valid, "runner"))

    first = sink._collect_batch(0.0)
    sink._send(first)
    second = sink._collect_batch(0.0)
    sink._send(second)

    assert len(first) == dl._BATCH_MAX_RECORDS
    assert len(second) == 2
    assert delivered == ["valid"]


def test_a_batch_of_unredactable_rows_still_retries_held_rows(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Dropping every row of a batch must not cost a sender its chance to retry held rows."""
    sink, inserted, _ = _command_secret_sink(monkeypatch, [1, 0])
    monkeypatch.setattr(dl, "_diag_last", {})
    send = sink._redacting(sink._post)
    valid = logging.LogRecord("test", logging.INFO, __file__, 1, "valid", (), None)
    malformed = logging.LogRecord("test", logging.INFO, __file__, 1, "malformed", (), None)
    malformed.captured_stack_trace = 1

    send([dl._capture_row(valid, "runner")])  # the token mint fails, so the row is held
    assert inserted == []
    assert sink._has_held_rows()
    sink._mint_retry_at = 0.0  # backoff elapsed; the next mint succeeds

    with caplog.at_level(logging.WARNING, logger="omnigent.debug_logging"):
        send([dl._capture_row(malformed, "runner")])

    assert [[row["message"] for row in json.loads(payload)] for payload in inserted] == [["valid"]]
    assert not sink._has_held_rows()
    assert "dropped 1 row(s) that could not be redacted" in caplog.text


def test_close_wakes_idle_worker_promptly() -> None:
    """Closing an idle sink does not wait out the worker's flush interval."""
    sink = dl.DebugLogHandler("runner", lambda batch: None)
    started = time.monotonic()
    sink.close(timeout=5.0)
    assert time.monotonic() - started < dl._FLUSH_INTERVAL_S / 2


# ── batching linger ─────────────────────────────────────────────────────────

# The longest a queued row may wait for company before its upload starts.
_LINGER_BOUND_S = 0.25
# A linger far longer than any close() timeout here: if close or the shutdown
# drain ever waited one out, these tests would time out instead of passing.
_LONG_LINGER_S = 30.0


class _Recorder:
    """A ``send`` that records each batch's messages and when it was sent."""

    def __init__(self) -> None:
        self.batches: list[tuple[float, list[str]]] = []
        self.lock = threading.Lock()

    def __call__(self, batch: list[dl.DebugLogRow]) -> None:
        with self.lock:
            self.batches.append((time.monotonic(), [str(row["message"]) for row in batch]))

    def messages(self) -> list[str]:
        with self.lock:
            return [message for _, batch in self.batches for message in batch]

    def wait_for(self, count: int, timeout: float = 5.0) -> None:
        deadline = time.monotonic() + timeout
        while len(self.messages()) < count:
            assert time.monotonic() < deadline, self.messages()
            time.sleep(0.01)


def test_rows_written_close_together_share_one_upload() -> None:
    """Rows logged a few milliseconds apart are sent as one batch, not one each."""
    recorder = _Recorder()
    sink = dl.DebugLogHandler("server", recorder)
    logger = _sink_logger("test.debug_logging.linger_groups", sink)
    try:
        for i in range(4):
            logger.info("row %d", i)
            time.sleep(0.02)
        recorder.wait_for(4)
    finally:
        logger.removeHandler(sink)
        sink.close(timeout=5.0)

    assert [batch for _, batch in recorder.batches] == [["row 0", "row 1", "row 2", "row 3"]]


def test_a_row_waits_at_most_the_linger_before_upload() -> None:
    """A steady trickle of rows still uploads each row within the linger bound."""
    recorder = _Recorder()
    sink = dl.DebugLogHandler("server", recorder)
    logger = _sink_logger("test.debug_logging.linger_bound", sink)
    emitted: dict[str, float] = {}
    try:
        for i in range(12):
            emitted[f"row {i}"] = time.monotonic()
            logger.info("row %d", i)
            time.sleep(0.1)
        recorder.wait_for(12)
    finally:
        logger.removeHandler(sink)
        sink.close(timeout=5.0)

    waits = [sent - emitted[message] for sent, batch in recorder.batches for message in batch]
    assert max(waits) <= _LINGER_BOUND_S + 0.2, waits
    assert recorder.messages() == [f"row {i}" for i in range(12)]
    assert len(recorder.batches) > 1, "a trickle must not wait for a full batch"


def test_a_row_queued_behind_an_upload_waits_only_what_is_left_of_the_linger(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The linger counts from when a batch's first row was logged, not when it was taken."""
    monkeypatch.setattr(dl, "_BATCH_LINGER_S", 1.0, raising=False)
    in_flight = threading.Event()
    release = threading.Event()
    recorder = _Recorder()

    def send(batch: list[dl.DebugLogRow]) -> None:
        if not in_flight.is_set():
            in_flight.set()
            release.wait(timeout=10.0)
        recorder(batch)

    sink = dl.DebugLogHandler("server", send)
    logger = _sink_logger("test.debug_logging.linger_anchor", sink)
    try:
        logger.info("first")
        assert in_flight.wait(timeout=5.0)
        logger.info("queued behind the upload")
        # By the time the upload ends, the queued row is older than the linger.
        time.sleep(1.2)
        released_at = time.monotonic()
        release.set()
        recorder.wait_for(2)
    finally:
        logger.removeHandler(sink)
        sink.close(timeout=5.0)

    sent_at, batch = recorder.batches[-1]
    assert batch == ["queued behind the upload"]
    assert sent_at - released_at < 0.5, sent_at - released_at


def test_linger_deadline_counts_from_when_the_row_was_logged() -> None:
    """The deadline is T after the row's client_time, clamped to [now, now + T]."""
    linger = 0.25
    now_wall = time.time()

    def left(age_s: float) -> float:
        row = {"client_time": int((now_wall - age_s) * 1_000_000)}
        return dl._linger_deadline(row, linger) - time.monotonic()

    assert 0.15 <= left(0.05) <= 0.2 + 0.01
    assert left(1.0) <= 0.01, "a row older than the linger goes out at once"
    assert linger - 0.01 <= left(-60.0) <= linger + 0.01, "a clock step back waits at most T"
    assert linger - 0.01 <= dl._linger_deadline({}, linger) - time.monotonic() <= linger + 0.01


def test_rows_held_after_a_failed_token_mint_do_not_wait_for_more(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Once rows are held for a token retry, the next row's upload doesn't linger."""
    monkeypatch.setenv(dl.CLIENT_ID_ENV_VAR, "cid")
    monkeypatch.setenv(dl.CLIENT_SECRET_COMMAND_ENV_VAR, "credential-helper")
    monkeypatch.setenv(dl.WORKSPACE_URL_ENV_VAR, "https://workspace.example.com")
    monkeypatch.setenv(dl.ENDPOINT_ENV_VAR, _INSERT_URL)
    monkeypatch.setattr(dl.DebugLogHandler, "_FLUSH_WAIT", 30.0)
    monkeypatch.setattr(dl, "_BATCH_LINGER_S", 2.0, raising=False)
    monkeypatch.setattr(dl, "_MINT_RETRY_INITIAL_S", 0.05)
    outcomes = iter((1, 0))
    delivered = threading.Event()
    payloads: list[str] = []

    def run(*_: object, **__: object) -> object:
        returncode = next(outcomes, 0)
        return type("Completed", (), {"returncode": returncode, "stdout": "secret"})()

    class Client:
        def post(self, url: str, **kwargs: object) -> httpx.Response:
            if url.endswith("/oidc/v1/token"):
                return httpx.Response(200, json={"access_token": "token", "expires_in": 3600})
            payloads.append(kwargs["content"])  # type: ignore[arg-type]
            delivered.set()
            return httpx.Response(200)

        def close(self) -> None:
            pass

    monkeypatch.setattr(dl.subprocess, "run", run)
    monkeypatch.setattr(dl.httpx, "Client", lambda **_: Client())
    config = dl.config_from_env()
    assert config is not None
    sink = dl.ZerobusLogHandler(config, "runner")
    try:
        sink.emit(logging.LogRecord("omnigent.test", logging.INFO, __file__, 1, "early", (), None))
        deadline = time.monotonic() + 10.0
        while not sink._has_held_rows():
            assert time.monotonic() < deadline, "the failed mint never held the row"
            time.sleep(0.01)
        while time.monotonic() < sink._mint_retry_at:  # past the mint backoff
            time.sleep(0.01)
        started = time.monotonic()
        sink.emit(logging.LogRecord("omnigent.test", logging.INFO, __file__, 1, "later", (), None))
        assert delivered.wait(timeout=5.0)
        elapsed = time.monotonic() - started
    finally:
        sink.close()

    assert [row["message"] for row in json.loads(payloads[0])] == ["early", "later"]
    assert elapsed < 1.0, elapsed


def test_close_cuts_a_linger_short_and_ships_every_row(monkeypatch: pytest.MonkeyPatch) -> None:
    """close() during a linger sends the waiting rows at once instead of waiting it out."""
    monkeypatch.setattr(dl, "_BATCH_LINGER_S", _LONG_LINGER_S, raising=False)
    recorder = _Recorder()
    sink = dl.DebugLogHandler("server", recorder)
    logger = _sink_logger("test.debug_logging.linger_close", sink)
    try:
        for i in range(3):
            logger.info("row %d", i)
        time.sleep(0.1)
        started = time.monotonic()
        sink.close(timeout=5.0)
        elapsed = time.monotonic() - started
    finally:
        logger.removeHandler(sink)

    assert recorder.messages() == ["row 0", "row 1", "row 2"]
    assert elapsed < dl._FLUSH_INTERVAL_S / 2, elapsed


def test_close_never_waits_on_a_linger(monkeypatch: pytest.MonkeyPatch) -> None:
    """An idle close stays prompt, and a backlog still drains in full, under a long linger."""
    monkeypatch.setattr(dl, "_BATCH_LINGER_S", _LONG_LINGER_S, raising=False)
    idle = dl.DebugLogHandler("server", lambda batch: None)
    started = time.monotonic()
    idle.close(timeout=5.0)
    assert time.monotonic() - started < dl._FLUSH_INTERVAL_S / 2

    recorder = _Recorder()
    sink = dl.DebugLogHandler("server", recorder)
    logger = _sink_logger("test.debug_logging.linger_backlog", sink)
    try:
        for i in range(dl._BATCH_MAX_RECORDS + 51):
            logger.info("row %d", i)
        logger.critical("server exiting")
        started = time.monotonic()
        sink.close(timeout=5.0)
        elapsed = time.monotonic() - started
    finally:
        logger.removeHandler(sink)

    delivered = recorder.messages()
    assert len(delivered) == dl._BATCH_MAX_RECORDS + 52
    assert delivered[-1] == "server exiting"
    assert elapsed < dl._FLUSH_INTERVAL_S / 2, elapsed


def test_shutdown_drain_never_lingers_on_a_bare_sink(monkeypatch: pytest.MonkeyPatch) -> None:
    """Once close() has set the drain deadline, the sender loop stops lingering.

    The sink is built without ``__init__``, as integrations' tests do, so the
    sender loop must not depend on attributes only ``__init__`` sets.
    """
    monkeypatch.setattr(dl, "_BATCH_LINGER_S", _LONG_LINGER_S, raising=False)
    sink = object.__new__(dl.DebugLogHandler)
    sink._queue = queue.Queue()
    sink._stop = threading.Event()
    sent: list[list[str]] = []

    def send(batch: list[dl.DebugLogRow]) -> None:
        sent.append([str(row["message"]) for row in batch])
        sink._stop.set()

    sink._send = send
    for i in range(3):
        sink._queue.put({"message": f"row {i}"})
    sink._drain_deadline = time.monotonic() + 5.0
    worker = threading.Thread(target=sink._run, daemon=True)
    worker.start()
    worker.join(timeout=5.0)

    assert not worker.is_alive(), "the drain waited out the linger"
    assert sent == [["row 0", "row 1", "row 2"]]


def test_bare_sink_collects_queued_rows() -> None:
    """_collect_batch needs only the queue, so sinks built without __init__ still work."""
    sink = object.__new__(dl.DebugLogHandler)
    sink._queue = queue.Queue()
    for i in range(3):
        sink._queue.put({"message": f"row {i}"})

    assert [row["message"] for row in sink._collect_batch(0.0)] == ["row 0", "row 1", "row 2"]
    assert sink._collect_batch(0.0) == []


def test_ending_the_linger_ships_a_waiting_batch_at_once(monkeypatch: pytest.MonkeyPatch) -> None:
    """end_debug_log_linger() sends rows already waiting, and later rows don't wait."""
    monkeypatch.setattr(dl, "_BATCH_LINGER_S", _LONG_LINGER_S)
    recorder = _Recorder()
    sink = dl.DebugLogHandler("server", recorder)
    logger = _sink_logger("test.debug_logging.linger_end", sink)
    try:
        logger.info("waiting 0")
        logger.info("waiting 1")
        time.sleep(0.1)
        assert recorder.messages() == [], "the rows should still be waiting for a batch"
        dl.end_debug_log_linger()
        recorder.wait_for(2)
        logger.info("later")
        recorder.wait_for(3)
    finally:
        logger.removeHandler(sink)
        sink.close(timeout=5.0)

    assert [batch for _, batch in recorder.batches] == [["waiting 0", "waiting 1"], ["later"]]


def test_ending_the_linger_without_a_sink_is_a_noop(monkeypatch: pytest.MonkeyPatch) -> None:
    """With no sink in the process, ending the linger (twice) neither fails nor makes one."""
    monkeypatch.setattr(dl, "_live_sinks", weakref.WeakSet())
    monkeypatch.setattr(dl, "_active_sink", None)
    dl.end_debug_log_linger()
    dl.end_debug_log_linger()
    assert dl._linger_ended is True
    assert dl._active_sink is None
    assert not dl.debug_sink_enabled()


def test_ending_the_linger_never_waits_on_an_upload() -> None:
    """end_debug_log_linger() returns at once, even while a sink's upload is stuck."""
    in_flight = threading.Event()
    release = threading.Event()

    def send(batch: list[dl.DebugLogRow]) -> None:
        in_flight.set()
        release.wait(timeout=10.0)

    sink = dl.DebugLogHandler("server", send)
    logger = _sink_logger("test.debug_logging.linger_end_nonblocking", sink)
    try:
        logger.info("stuck")
        assert in_flight.wait(timeout=5.0)
        started = time.monotonic()
        dl.end_debug_log_linger()
        elapsed = time.monotonic() - started
    finally:
        release.set()
        logger.removeHandler(sink)
        sink.close(timeout=5.0)

    assert elapsed < 1.0, elapsed


def test_server_shutdown_ships_a_waiting_batch(monkeypatch: pytest.MonkeyPatch) -> None:
    """The server's shutdown, on its own, sends rows still waiting for a batch."""
    import uvicorn
    import uvicorn.server

    from omnigent.runtime import session_stream
    from omnigent.server import shutdown_state
    from omnigent.server.graceful_shutdown import ShutdownSignalingServer

    async def _app(scope: object, receive: object, send: object) -> None:
        pass

    async def _base_shutdown(self: uvicorn.server.Server, sockets: object = None) -> None:
        pass

    monkeypatch.setattr(dl, "_BATCH_LINGER_S", _LONG_LINGER_S)
    monkeypatch.setattr(shutdown_state, "_marked_at", None)
    monkeypatch.setattr(session_stream, "shutdown_all", lambda: None)
    monkeypatch.setattr(uvicorn.server.Server, "shutdown", _base_shutdown)
    recorder = _Recorder()
    sink = dl.DebugLogHandler("server", recorder)
    logger = _sink_logger("test.debug_logging.linger_server_shutdown", sink)
    try:
        logger.info("waiting 0")
        logger.info("waiting 1")
        time.sleep(0.1)
        assert recorder.messages() == [], "the rows should still be waiting for a batch"
        asyncio.run(ShutdownSignalingServer(uvicorn.Config(_app)).shutdown())
        recorder.wait_for(2)
    finally:
        logger.removeHandler(sink)
        sink.close(timeout=5.0)

    assert recorder.messages() == ["waiting 0", "waiting 1"]


def test_a_tunnel_close_code_does_not_end_the_linger(monkeypatch: pytest.MonkeyPatch) -> None:
    """A peer's 1012 close marks the shutdown window but leaves batching on.

    Any runner can send that close code, and the mark expires; only the server's
    own shutdown ends the linger.
    """
    from omnigent.server import shutdown_state

    monkeypatch.setattr(shutdown_state, "_marked_at", None)
    assert shutdown_state.note_tunnel_close_code(1012) is True
    assert shutdown_state.server_shutting_down()
    assert dl._linger_ended is False
    assert dl._batch_linger() == dl._BATCH_LINGER_S


def test_a_linger_provider_of_zero_sends_each_row_on_its_own() -> None:
    """With a provider returning 0, rows go out as soon as they're queued, as without a linger."""
    dl.set_debug_log_linger_provider(lambda: 0.0)
    recorder = _Recorder()
    sink = dl.DebugLogHandler("server", recorder)
    logger = _sink_logger("test.debug_logging.linger_provider_zero", sink)
    try:
        for i in range(3):
            logger.info("row %d", i)
            recorder.wait_for(i + 1)
    finally:
        logger.removeHandler(sink)
        sink.close(timeout=5.0)

    assert [batch for _, batch in recorder.batches] == [["row 0"], ["row 1"], ["row 2"]]


def _raising_linger() -> float:
    raise RuntimeError("linger provider failed")


@pytest.mark.parametrize(
    "provider",
    [_raising_linger, lambda: float("nan"), lambda: float("inf"), lambda: float("-inf")],
    ids=["raises", "nan", "inf", "-inf"],
)
def test_a_broken_linger_provider_falls_back_to_the_default(provider: object) -> None:
    """A provider that raises or returns a non-finite value leaves the default in place."""
    dl.set_debug_log_linger_provider(provider)  # type: ignore[arg-type]
    assert dl._batch_linger() == dl._BATCH_LINGER_S


def test_an_oversized_linger_provider_is_clamped_and_still_delivers() -> None:
    """A huge finite linger is clamped, so a waiting batch is never lost to a timeout error."""
    dl.set_debug_log_linger_provider(lambda: 1e10)
    recorder = _Recorder()
    sink = dl.DebugLogHandler("server", recorder)
    logger = _sink_logger("test.debug_logging.linger_provider_huge", sink)
    try:
        logger.info("row")
        time.sleep(0.2)
        sink.close(timeout=5.0)
    finally:
        logger.removeHandler(sink)

    assert recorder.messages() == ["row"], "the row waiting on an oversized linger was lost"
    assert dl._batch_linger() == dl._MAX_BATCH_LINGER_S


def test_server_shutdown_ends_the_linger_off_the_event_loop_before_marking(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ShutdownSignalingServer ends the linger in a worker thread, then marks the shutdown."""
    import uvicorn
    import uvicorn.server

    from omnigent.runtime import session_stream
    from omnigent.server import shutdown_state
    from omnigent.server.graceful_shutdown import ShutdownSignalingServer

    calls: list[tuple[str, int]] = []

    async def _app(scope: object, receive: object, send: object) -> None:
        pass

    async def _base_shutdown(self: uvicorn.server.Server, sockets: object = None) -> None:
        calls.append(("base", threading.get_ident()))

    monkeypatch.setattr(
        dl, "end_debug_log_linger", lambda: calls.append(("end", threading.get_ident()))
    )
    monkeypatch.setattr(
        dl, "flush_debug_log_uploads", lambda: calls.append(("flush", threading.get_ident()))
    )
    monkeypatch.setattr(
        shutdown_state,
        "mark_server_shutting_down",
        lambda: calls.append(("mark", threading.get_ident())),
    )
    monkeypatch.setattr(session_stream, "shutdown_all", lambda: None)
    monkeypatch.setattr(uvicorn.server.Server, "shutdown", _base_shutdown)

    async def run() -> int:
        await ShutdownSignalingServer(uvicorn.Config(_app)).shutdown()
        return threading.get_ident()

    loop_thread = asyncio.run(run())
    assert [name for name, _ in calls] == ["end", "mark", "base", "flush"]
    assert calls[0][1] != loop_thread, "end_debug_log_linger ran on the event loop"
    assert calls[3][1] != loop_thread, "flush_debug_log_uploads ran on the event loop"


def test_a_changed_linger_takes_effect_from_the_next_batch() -> None:
    """The provider is read once per batch, so a new value applies to the next one."""
    value = [0.0]
    dl.set_debug_log_linger_provider(lambda: value[0])
    recorder = _Recorder()
    sink = dl.DebugLogHandler("server", recorder)
    logger = _sink_logger("test.debug_logging.linger_provider_change", sink)
    try:
        logger.info("alone")
        recorder.wait_for(1)
        value[0] = 1.0
        for i in range(3):
            logger.info("grouped %d", i)
            time.sleep(0.02)
        recorder.wait_for(4)
    finally:
        logger.removeHandler(sink)
        sink.close(timeout=5.0)

    assert [batch for _, batch in recorder.batches] == [
        ["alone"],
        ["grouped 0", "grouped 1", "grouped 2"],
    ]


def test_clearing_the_linger_provider_restores_the_default() -> None:
    """set_debug_log_linger_provider(None) goes back to _BATCH_LINGER_S."""
    dl.set_debug_log_linger_provider(lambda: 3.0)
    assert dl._batch_linger() == 3.0
    dl.set_debug_log_linger_provider(lambda: -1.0)
    assert dl._batch_linger() == 0.0
    dl.set_debug_log_linger_provider(None)
    assert dl._batch_linger() == dl._BATCH_LINGER_S


def test_a_sink_is_registered_before_its_worker_starts(monkeypatch: pytest.MonkeyPatch) -> None:
    """end_debug_log_linger() reaches a sink from the moment its worker can wait on a batch."""
    seen: list[bool] = []
    start = dl.DebugLogHandler._start_worker

    def recording_start(self: dl.DebugLogHandler) -> None:
        seen.append(self in dl._live_sinks)
        start(self)

    monkeypatch.setattr(dl.DebugLogHandler, "_start_worker", recording_start)
    sink = dl.DebugLogHandler("server", lambda batch: None)
    sink.close(timeout=5.0)
    assert seen[:1] == [True]


def test_lingering_batches_stay_within_the_record_cap() -> None:
    """A backlog uploads in batches of at most _BATCH_MAX_RECORDS, in order."""
    in_flight = threading.Event()
    release = threading.Event()
    recorder = _Recorder()

    def send(batch: list[dl.DebugLogRow]) -> None:
        if not in_flight.is_set():
            in_flight.set()
            release.wait(timeout=5.0)
        recorder(batch)

    sink = dl.DebugLogHandler("server", send)
    logger = _sink_logger("test.debug_logging.linger_cap", sink)
    total = 2 * dl._BATCH_MAX_RECORDS + 50
    try:
        logger.info("first")
        assert in_flight.wait(timeout=5.0)
        for i in range(total):
            logger.info("row %d", i)
        release.set()
        recorder.wait_for(total + 1)
    finally:
        logger.removeHandler(sink)
        sink.close(timeout=5.0)

    assert max(len(batch) for _, batch in recorder.batches) <= dl._BATCH_MAX_RECORDS
    assert recorder.messages() == ["first", *(f"row {i}" for i in range(total))]


@pytest.mark.parametrize("source", ["harness", "runner", "host", "cli"])
def test_only_the_server_sink_waits_for_more_rows(source: str) -> None:
    """A non-server sink uploads a row as soon as it is queued, whatever the linger.

    Those processes have no shutdown hook that ends the wait, and a SIGTERM can
    skip the atexit drain, so a waiting row would be lost.
    """
    dl.set_debug_log_linger_provider(lambda: dl._MAX_BATCH_LINGER_S)
    recorder = _Recorder()
    sink = dl.DebugLogHandler(source, recorder)
    logger = _sink_logger(f"test.debug_logging.no_linger_{source}", sink)
    try:
        logger.info("row")
        recorder.wait_for(1, timeout=3.0)
    finally:
        logger.removeHandler(sink)
        sink.close(timeout=5.0)

    assert [batch for _, batch in recorder.batches] == [["row"]]


def test_flushing_uploads_waits_for_an_upload_in_flight() -> None:
    """flush_debug_log_uploads() returns once a row being uploaded has been sent."""
    entered, release = threading.Event(), threading.Event()
    recorder = _Recorder()

    def send(batch: list[dl.DebugLogRow]) -> None:
        entered.set()
        release.wait(timeout=10.0)
        recorder(batch)

    sink = dl.DebugLogHandler("server", send)
    logger = _sink_logger("test.debug_logging.flush_in_flight", sink)
    result: list[bool] = []
    try:
        dl.end_debug_log_linger()
        logger.info("row")
        assert entered.wait(timeout=5.0)
        flusher = threading.Thread(target=lambda: result.append(dl.flush_debug_log_uploads(10.0)))
        flusher.start()
        flusher.join(timeout=0.3)
        assert flusher.is_alive(), "the flush returned before the upload finished"
        release.set()
        flusher.join(timeout=10.0)
        assert result == [True]
        assert recorder.messages() == ["row"]
    finally:
        release.set()
        logger.removeHandler(sink)
        sink.close(timeout=5.0)


def test_flushing_uploads_sends_a_row_still_waiting_for_its_batch() -> None:
    """After the linger ends, a flush covers a row that was held back for company."""
    dl.set_debug_log_linger_provider(lambda: dl._MAX_BATCH_LINGER_S)
    recorder = _Recorder()
    sink = dl.DebugLogHandler("server", recorder)
    logger = _sink_logger("test.debug_logging.flush_lingering", sink)
    try:
        logger.info("row")
        assert recorder.messages() == []  # held: the linger is far longer than this test
        dl.end_debug_log_linger()
        assert dl.flush_debug_log_uploads(5.0) is True
        assert recorder.messages() == ["row"]
    finally:
        logger.removeHandler(sink)
        sink.close(timeout=5.0)


def test_flushing_uploads_is_bounded_by_its_timeout() -> None:
    """A stuck upload can't hold a shutdown past the flush timeout."""
    entered, release = threading.Event(), threading.Event()

    def send(batch: list[dl.DebugLogRow]) -> None:
        entered.set()
        release.wait(timeout=10.0)

    sink = dl.DebugLogHandler("server", send)
    logger = _sink_logger("test.debug_logging.flush_bounded", sink)
    try:
        dl.end_debug_log_linger()
        logger.info("row")
        assert entered.wait(timeout=5.0)
        started = time.monotonic()
        assert dl.flush_debug_log_uploads(0.3) is False
        assert time.monotonic() - started < 1.5
    finally:
        release.set()
        logger.removeHandler(sink)
        sink.close(timeout=5.0)


def test_flushing_uploads_with_nothing_queued_returns_at_once() -> None:
    """An idle sink, a closed one, or none at all adds no shutdown wait."""
    idle = dl.DebugLogHandler("server", lambda batch: None)
    closed = dl.DebugLogHandler("server", lambda batch: None)
    closed.close(timeout=5.0)
    try:
        started = time.monotonic()
        assert dl.flush_debug_log_uploads(5.0) is True
        assert time.monotonic() - started < 0.5
    finally:
        idle.close(timeout=5.0)


def test_a_flush_marker_never_ends_the_shutdown_drain_early() -> None:
    """Rows queued behind a pending flush still drain when close() stops the worker."""
    entered, release = threading.Event(), threading.Event()
    recorder = _Recorder()

    def send(batch: list[dl.DebugLogRow]) -> None:
        if not entered.is_set():
            entered.set()
            release.wait(timeout=10.0)
        recorder(batch)

    sink = dl.DebugLogHandler("server", send)
    logger = _sink_logger("test.debug_logging.flush_then_close", sink)
    flushed: list[bool] = []
    try:
        dl.end_debug_log_linger()
        logger.info("in flight")
        assert entered.wait(timeout=5.0)
        flusher = threading.Thread(target=lambda: flushed.append(dl.flush_debug_log_uploads(10.0)))
        flusher.start()
        _wait_until(lambda: sink._queue.qsize() == 1)  # the flush marker
        logger.info("behind the marker")
        closer = threading.Thread(target=lambda: sink.close(timeout=10.0))
        closer.start()
        _wait_until(sink._stop.is_set)
        release.set()
        closer.join(timeout=10.0)
        flusher.join(timeout=10.0)
    finally:
        release.set()
        logger.removeHandler(sink)
        sink.close(timeout=5.0)

    assert recorder.messages() == ["in flight", "behind the marker"]
    assert flushed == [True]


def _wait_until(condition: Callable[[], bool], timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < deadline, "condition never held"
        time.sleep(0.01)


class _WakeupTakesFreedSlotQueue(queue.Queue):  # type: ignore[type-arg]
    """A full queue where a shutdown wakeup lands right after emit() sheds a row."""

    def get_nowait(self):  # type: ignore[no-untyped-def]
        item = super().get_nowait()
        dl.end_debug_log_linger()  # queues its wakeup into the slot just freed
        return item


def test_a_shutdown_wakeup_racing_a_full_queue_never_raises_into_logging(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """emit() on a full queue drops its row, not raises, when a wakeup takes the freed slot."""
    stop_worker = threading.Event()
    # A worker that never drains, so the queue stays exactly as the test sets it.
    monkeypatch.setattr(dl.DebugLogHandler, "_run", lambda self: stop_worker.wait(10.0))
    sink = dl.DebugLogHandler("server", lambda batch: None)
    racing: queue.Queue[object] = _WakeupTakesFreedSlotQueue(maxsize=1)
    racing.put_nowait({"message": "oldest"})
    sink._queue = racing  # type: ignore[assignment]
    record = logging.LogRecord("omnigent.test", logging.INFO, __file__, 1, "newest", None, None)
    try:
        sink.emit(record)  # must not raise queue.Full
        assert dl._linger_ended
        assert racing.get_nowait() is dl._CLOSE_WAKEUP
    finally:
        stop_worker.set()
        sink._thread.join(timeout=5.0)
        sink.close(timeout=1.0)


_HARNESS_CHILD = """
import json, logging, sys, time
from omnigent import debug_logging as dl
from omnigent.process_logging import configure_process_logging

out, log_path = sys.argv[1], sys.argv[2]

def send(batch):
    with open(out, "a", encoding="utf-8") as f:
        for row in batch:
            f.write(json.dumps(row["message"]) + "\\n")

# The longest linger an integration may set: a waiting row is easy to tell apart.
dl.set_debug_log_linger_provider(lambda: dl._MAX_BATCH_LINGER_S)
configure_process_logging("harness", log_path=log_path, debug_log_send=send)
logging.getLogger("omnigent.test_harness_child").warning("harness row before SIGTERM")
print("logged", flush=True)
time.sleep(120)
"""


def test_a_harness_child_killed_by_sigterm_keeps_its_logged_rows(tmp_path: Path) -> None:
    """A real harness-logging process loses no uploaded row to a SIGTERM.

    Harness children are stopped with SIGTERM and never end the linger, so their
    sink must not hold a row back waiting for more.
    """
    out = tmp_path / "rows.jsonl"
    child = subprocess.Popen(
        [sys.executable, "-c", _HARNESS_CHILD, str(out), str(tmp_path / "harness.log")],
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert child.stdout is not None
        assert child.stdout.readline().strip() == "logged"
        # Generous for a loaded box, still far below the 10 s linger.
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline and not (out.exists() and out.read_text()):
            time.sleep(0.02)
        child.send_signal(signal.SIGTERM)
        child.wait(timeout=30)
    finally:
        if child.poll() is None:
            child.kill()
            child.wait(timeout=30)

    rows = [json.loads(line) for line in out.read_text().splitlines()] if out.exists() else []
    assert "harness row before SIGTERM" in rows, rows


# ── bounded shutdown drain ──────────────────────────────────────────────────


def test_close_drain_stops_at_the_deadline_and_counts_the_rest(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A slow endpoint can't stretch close(); unsent rows are dropped and counted."""
    monkeypatch.setattr(dl, "_diag_last", {})
    caplog.set_level(logging.WARNING, logger=dl.__name__)
    delivered: list[str] = []
    gate = threading.Event()

    def slow_send(batch: list[dl.DebugLogRow]) -> None:
        gate.wait(timeout=5)
        time.sleep(0.2)
        delivered.extend(str(row["message"]) for row in batch)

    sink = dl.DebugLogHandler("runner", slow_send)
    logger = _sink_logger("test.debug_logging.bounded", sink)
    try:
        for i in range(500):
            logger.info("row %d", i)
        gate.set()
        started = time.monotonic()
        sink.close(timeout=0.5)
        elapsed = time.monotonic() - started
    finally:
        logger.removeHandler(sink)
    sink._thread.join(timeout=5)  # let a batch already being sent finish

    assert elapsed < 0.9
    (drop,) = [r for r in caplog.records if "shutdown deadline passed" in r.getMessage()]
    dropped = int(drop.getMessage().split("dropped ")[1].split(" ")[0])
    assert 0 < len(delivered) < 500
    assert len(delivered) + dropped == 500  # nothing both sent and dropped


class _FakeZerobus:
    """Fake httpx client: mints a token, answers inserts from a script."""

    def __init__(
        self,
        outcomes: list[object],
        *,
        mint_delay: float = 0.0,
        insert_delay: float = 0.0,
        mint_gate: threading.Event | None = None,
        insert_gate: threading.Event | None = None,
    ) -> None:
        self._outcomes = outcomes
        self._mint_delay = mint_delay
        self._insert_delay = insert_delay
        self._mint_gate = mint_gate
        self._insert_gate = insert_gate
        self.mints = 0
        self.inserts = 0
        self.insert_timeouts: list[float] = []
        self.inserted: list[str] = []
        self.in_mint = threading.Event()
        self.in_insert = threading.Event()

    def post(self, url: str, **kwargs: object) -> httpx.Response:
        if url.endswith("/oidc/v1/token"):
            self.mints += 1
            self.in_mint.set()
            if self._mint_gate is not None:
                self._mint_gate.wait(timeout=10)
            time.sleep(self._mint_delay)
            return httpx.Response(200, json={"access_token": "token", "expires_in": 3600})
        self.inserts += 1
        self.insert_timeouts.append(float(kwargs["timeout"]))  # type: ignore[arg-type]
        self.in_insert.set()
        if self._insert_gate is not None:
            self._insert_gate.wait(timeout=10)
        time.sleep(self._insert_delay)
        outcome = self._outcomes[min(self.inserts, len(self._outcomes)) - 1]
        if isinstance(outcome, BaseException):
            raise outcome
        assert isinstance(outcome, int)
        if outcome == 200:
            self.inserted.extend(r["message"] for r in json.loads(str(kwargs["content"])))
        return httpx.Response(outcome)

    def close(self) -> None:
        pass


def _bare_zerobus_sink(client: object) -> dl.ZerobusLogHandler:
    config = dl.config_from_env()
    assert config is not None
    sink = object.__new__(dl.ZerobusLogHandler)
    sink._config = config
    sink._client = client  # type: ignore[assignment]
    sink._tokens = dl._TokenSource(config, client)  # type: ignore[arg-type]
    sink._delivered_any = False
    sink._reset_held_rows()
    return sink


@pytest.mark.parametrize(
    ("outcomes", "inserts"),
    [
        # The insert may have landed: resending could duplicate it.
        ([httpx.ReadTimeout("slow")], 1),
        ([httpx.RemoteProtocolError("reset")], 1),
        # Never sent: safe to retry.
        ([httpx.ConnectError("offline")], 3),
        ([httpx.ConnectError("blip"), 200], 2),
    ],
)
def test_post_retries_only_requests_that_cannot_have_landed(
    _configured_env: None,
    monkeypatch: pytest.MonkeyPatch,
    outcomes: list[object],
    inserts: int,
) -> None:
    monkeypatch.setattr(dl.time, "sleep", lambda _s: None)
    client = _FakeZerobus(outcomes)
    _bare_zerobus_sink(client)._post([{"message": "m"}])
    assert client.inserts == inserts


def test_post_during_the_drain_fits_the_deadline(_configured_env: None) -> None:
    client = _FakeZerobus([200])
    sink = _bare_zerobus_sink(client)
    sink._drain_deadline = time.monotonic() + 0.5

    sink._post([{"message": "m"}])

    assert client.inserts == 1
    assert 0 < client.insert_timeouts[0] <= 0.5


@pytest.mark.parametrize(
    ("budget", "mint_delay"),
    [(-1.0, 0.0), (0.25, 0.2)],
    ids=["spent-deadline", "mint-uses-up-the-budget"],
)
def test_post_sends_nothing_without_time_left(
    _configured_env: None, budget: float, mint_delay: float
) -> None:
    client = _FakeZerobus([200], mint_delay=mint_delay)
    sink = _bare_zerobus_sink(client)
    sink._drain_deadline = time.monotonic() + budget

    with pytest.raises(dl._ShutdownDeadline):
        sink._post([{"message": "m"}])

    assert client.inserts == 0
    assert client.mints == (0 if budget < 0 else 1)  # no mint starts without time left


def test_shutdown_mint_never_runs_an_unresolved_secret_command(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The secret command is an unbounded subprocess; never run it at shutdown."""
    monkeypatch.setenv(dl.CLIENT_ID_ENV_VAR, "cid")
    monkeypatch.setenv(dl.CLIENT_SECRET_COMMAND_ENV_VAR, "credential-helper")
    monkeypatch.setenv(dl.WORKSPACE_URL_ENV_VAR, "https://ws.cloud.databricks.com")
    monkeypatch.setenv(dl.ENDPOINT_ENV_VAR, _INSERT_URL)
    config = dl.config_from_env()
    assert config is not None
    ran: list[object] = []
    monkeypatch.setattr(dl.subprocess, "run", lambda *a, **_k: ran.append(a))
    tokens = dl._TokenSource(config, _FakeZerobus([200]))  # type: ignore[arg-type]

    assert tokens.token(deadline=time.monotonic() + 1) is None
    assert ran == []


def _live_zerobus_sink(
    monkeypatch: pytest.MonkeyPatch, client: _FakeZerobus
) -> tuple[dl.ZerobusLogHandler, logging.Logger]:
    monkeypatch.setattr(dl.DebugLogHandler, "_FLUSH_WAIT", 0.01)
    monkeypatch.setattr(dl.httpx, "Client", lambda **_: client)
    config = dl.config_from_env()
    assert config is not None
    sink = dl.ZerobusLogHandler(config, "host")
    return sink, _sink_logger(f"test.debug_logging.live.{id(sink)}", sink)


def _dropped_counts(caplog: pytest.LogCaptureFixture) -> list[int]:
    return [
        int(r.getMessage().split("dropped ")[1].split(" ")[0])
        for r in caplog.records
        if "shutdown deadline passed" in r.getMessage()
    ]


def test_close_reports_all_rows_discarded_after_post_budget_expires(
    _configured_env: None, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Once the worker exits, one diagnostic accounts for its discarded rows."""
    monkeypatch.setattr(dl, "_diag_last", {})
    caplog.set_level(logging.WARNING, logger=dl.__name__)
    gate = threading.Event()
    # The pre-close insert succeeds; the drain's next batch then fails before
    # reaching ZeroBus until _post() itself runs out of budget mid-retry, and
    # the drain drops the rest of the queue.
    client = _FakeZerobus(
        [200, httpx.ConnectError("offline")], insert_gate=gate, insert_delay=0.15
    )
    sink, logger = _live_zerobus_sink(monkeypatch, client)
    try:
        logger.info("first")
        assert client.in_insert.wait(timeout=2)
        for i in range(249):
            logger.info("row %d", i)
        threading.Timer(0.05, gate.set).start()  # the pre-close insert returns mid-close
        sink.close(timeout=0.5)
    finally:
        logger.removeHandler(sink)
    sink._thread.join(timeout=5)  # accounting can finish after close() returns

    drops = _dropped_counts(caplog)
    assert client.inserted == ["first"]
    assert drops == [249]  # one diagnostic, every unsent row counted


def test_close_deadline_is_observed_after_inflight_token_mint(
    _configured_env: None, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A mint that began before close() and finishes after the deadline starts no insert."""
    monkeypatch.setattr(dl, "_diag_last", {})
    caplog.set_level(logging.WARNING, logger=dl.__name__)
    mint_gate = threading.Event()
    client = _FakeZerobus([200], mint_gate=mint_gate)
    sink, logger = _live_zerobus_sink(monkeypatch, client)
    try:
        logger.info("waiting on the token")
        assert client.in_mint.wait(timeout=2)
        sink.close(timeout=0.2)
        mint_gate.set()  # the mint finishes only after the deadline
    finally:
        logger.removeHandler(sink)
    sink._thread.join(timeout=5)

    assert client.inserts == 0
    assert _dropped_counts(caplog) == [1]


def test_close_deadline_is_observed_after_inflight_insert_fails(
    _configured_env: None, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A failed pre-close insert isn't retried past the deadline with a fresh 10s timeout."""
    monkeypatch.setattr(dl, "_diag_last", {})
    caplog.set_level(logging.WARNING, logger=dl.__name__)
    insert_gate = threading.Event()
    client = _FakeZerobus([httpx.ConnectError("offline")], insert_gate=insert_gate)
    sink, logger = _live_zerobus_sink(monkeypatch, client)
    try:
        logger.info("in flight")
        assert client.in_insert.wait(timeout=2)
        sink.close(timeout=0.2)
        insert_gate.set()  # fails with ConnectError after the deadline
    finally:
        logger.removeHandler(sink)
    sink._thread.join(timeout=5)

    assert client.inserts == 1
    assert _dropped_counts(caplog) == [1]


def test_near_deadline_auth_rejection_does_not_start_a_new_mint(_configured_env: None) -> None:
    client = _FakeZerobus([401, 200], insert_delay=0.25)
    sink = _bare_zerobus_sink(client)
    sink._drain_deadline = time.monotonic() + 0.3  # the 401 lands with ~0.05s left

    with pytest.raises(dl._ShutdownDeadline):
        sink._post([{"message": "m"}])

    assert client.mints == 1
    assert client.inserts == 1


def test_stage_timings_split_wall_time_into_marked_stages() -> None:
    """Each mark closes the stage since the previous one; repeats accumulate."""
    moments = iter([0.0, 0.010, 0.250, 0.300, 0.400])
    timings = dl.StageTimings(clock=lambda: next(moments))

    timings.mark("config")
    timings.mark("catalog")
    timings.mark("config")

    assert timings.attributes() == {"config_ms": 60, "catalog_ms": 240, "total_ms": 400}
