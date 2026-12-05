"""The server's runner-tunnel allow-list holds token-derived runner ids, not token strings."""

from __future__ import annotations

import pytest

from omnigent.runner.identity import RUNNER_TUNNEL_TOKEN_HEADER, token_bound_runner_id
from omnigent.server.routes._sessions.helpers import _runner_tunnel_proves_bound_runner
from omnigent.server.routes.runner_tunnel import _expected_runner_id_from_headers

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
