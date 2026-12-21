"""Tenant verifiers for per-user harness logins (core shell).

Plug into the ``verifier`` seam of
:class:`~omnigent.server.harness_logins.HarnessLoginConfig`:
``(cli, secret) -> tenant dict | None``. The login broker also uses these
parsers to attest identity right after harvest. A verifier returns only
non-secret tenant identity (organization id, hosted domain, seat-assigning
org, account email); it never logs or returns token material. Any vendor
error, unexpected shape, or missing identity returns ``None`` so the
enterprise allowlist check fails closed.

This core ships the dispatch shell only: no per-harness verifier is
registered yet, so every call returns ``None`` (fail closed). Each harness
layer adds its vendor-shape parser and ``_verify_*`` method here, with the
shape-honesty notes for that vendor.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable, Mapping
from typing import Any

import httpx

_logger = logging.getLogger(__name__)

_HTTP_TIMEOUT_S = 15.0


def _string(value: Any) -> str | None:
    return value.strip() if isinstance(value, str) and value.strip() else None


def _first_string(source: Mapping[str, Any], keys: tuple[str, ...]) -> str | None:
    for key in keys:
        value = _string(source.get(key))
        if value:
            return value
    return None


class HarnessTenantVerifier:
    """Vendor-API tenant verifier; one instance serves every CLI.

    :param transport: Injectable httpx transport for tests (labelled
        fakes); ``None`` uses the real network. Only the fixed vendor
        endpoints above are ever called, with the connecting user's own
        access token.
    """

    def __init__(self, *, transport: httpx.AsyncBaseTransport | None = None) -> None:
        self._transport = transport

    def _client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(timeout=_HTTP_TIMEOUT_S, transport=self._transport)

    async def __call__(
        self,
        cli: str,
        secret: Mapping[str, Any],
    ) -> dict[str, Any] | None:
        """Verifier seam: ``(cli, secret) -> tenant | None`` (fail closed)."""
        access_token = _string(secret.get("access_token"))
        if not access_token:
            return None
        try:
            # Per-harness dispatch lands with each harness layer; the core
            # registers none, so verification fails closed (returns None).
            pass
        except Exception:  # noqa: BLE001 — verification failure must fail closed, not 500
            _logger.warning("harness login tenant verification failed: provider=%s", cli)
            return None
        return None


def make_tenant_verifier(
    *, transport: httpx.AsyncBaseTransport | None = None
) -> Callable[[str, Mapping[str, Any]], Awaitable[dict[str, Any] | None]]:
    """Build the verifier callable ``HarnessLoginConfig.verifier`` expects."""
    return HarnessTenantVerifier(transport=transport)
