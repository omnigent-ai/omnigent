"""The server's runner-tunnel allow-list holds token-derived runner ids, not token strings."""

from __future__ import annotations

import inspect
import logging
from pathlib import Path

import pytest

from omnigent.runner.identity import RUNNER_TUNNEL_TOKEN_HEADER, token_bound_runner_id
from omnigent.runtime.agent_cache import AgentCache
from omnigent.server.app import create_app
from omnigent.server.routes._sessions.helpers import _runner_tunnel_proves_bound_runner
from omnigent.server.routes.runner_tunnel import _expected_runner_id_from_headers
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.artifact_store.local import LocalArtifactStore
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore

_TOKEN = "allow-list-canary-token"


def test_a_derived_runner_id_on_the_allow_list_admits_its_token() -> None:
    """The token is accepted, and binds the id it derives to; the path must match that id."""
    headers = {RUNNER_TUNNEL_TOKEN_HEADER: _TOKEN}

    assert _expected_runner_id_from_headers(
        headers,
        allowed_tunnel_runner_ids=frozenset({token_bound_runner_id(_TOKEN)}),
    ) == token_bound_runner_id(_TOKEN)


def test_a_token_string_on_the_allow_list_is_not_a_member() -> None:
    """A raw token string in the allow-list does not authorize the token it spells."""
    headers = {RUNNER_TUNNEL_TOKEN_HEADER: _TOKEN}

    with pytest.raises(ValueError, match="not authorized"):
        _expected_runner_id_from_headers(headers, allowed_tunnel_runner_ids=frozenset({_TOKEN}))


def test_a_token_whose_id_is_not_on_the_allow_list_is_refused() -> None:
    """A different token is refused even when the allow-list is non-empty."""
    headers = {RUNNER_TUNNEL_TOKEN_HEADER: "some-other-token"}

    with pytest.raises(ValueError, match="not authorized"):
        _expected_runner_id_from_headers(
            headers,
            allowed_tunnel_runner_ids=frozenset({token_bound_runner_id(_TOKEN)}),
        )


def test_the_subagent_proof_accepts_an_allow_listed_token_by_its_derived_id() -> None:
    """The label gates still honour the allow-list, now through the derived id."""
    allowed = frozenset({token_bound_runner_id(_TOKEN)})

    assert _runner_tunnel_proves_bound_runner(
        tunnel_token=_TOKEN,
        bound_runner_id="runner_someone_else",
        allowed_tunnel_runner_ids=allowed,
    )
    assert not _runner_tunnel_proves_bound_runner(
        tunnel_token=_TOKEN,
        bound_runner_id="runner_someone_else",
        allowed_tunnel_runner_ids=frozenset({_TOKEN}),
    )


def test_create_app_keeps_its_positional_order() -> None:
    """New tunnel options are keyword-only, so positional callers still line up."""
    parameters = list(inspect.signature(create_app).parameters.values())
    positional = [p.name for p in parameters if p.kind is p.POSITIONAL_OR_KEYWORD]
    keyword_only = {p.name for p in parameters if p.kind is p.KEYWORD_ONLY}

    assert positional[5:8] == ["runner_tunnel_runner_ids", "comment_store", "policy_store"]
    assert {"allow_tokenless_runner_tunnel", "runner_tunnel_tokens"} <= keyword_only


def test_create_app_still_takes_binding_tokens_as_their_derived_ids(
    db_uri: str, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """The deprecated keyword joins the allow-list as derived ids, and says so once.

    :param db_uri: SQLite database URI.
    :param tmp_path: Pytest temp directory for artifacts and cache.
    :param caplog: Pytest log capture.
    """
    artifacts = LocalArtifactStore(str(tmp_path / "artifacts"))
    with caplog.at_level(logging.WARNING):
        app = create_app(
            agent_store=SqlAlchemyAgentStore(db_uri),
            file_store=SqlAlchemyFileStore(db_uri),
            conversation_store=SqlAlchemyConversationStore(db_uri),
            artifact_store=artifacts,
            agent_cache=AgentCache(artifact_store=artifacts, cache_dir=tmp_path / "cache"),
            runner_tunnel_runner_ids=frozenset({"runner-local"}),
            runner_tunnel_tokens=frozenset({_TOKEN}),
        )

    assert app.state.runner_tunnel_runner_ids == frozenset(
        {"runner-local", token_bound_runner_id(_TOKEN)}
    )
    deprecations = [
        r.getMessage() for r in caplog.records if "runner_tunnel_tokens" in r.getMessage()
    ]
    assert len(deprecations) == 1
    assert "0.26.0" in deprecations[0] and _TOKEN not in deprecations[0]
