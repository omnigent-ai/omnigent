"""Shared fixtures for CLI unit tests."""

from __future__ import annotations

import pytest


@pytest.fixture(autouse=True)
def _no_ambient_host(monkeypatch: pytest.MonkeyPatch) -> None:
    """Isolate the machine's own host identity and runner slice-key env var.

    ``databricks_request_headers`` (reached via ``_remote_headers``,
    ``open_daemon_client``, and the auth flow) resolves the slice key from,
    in order: an explicit ``host_id``, the ``OMNIGENT_RUNNER_SLICE_KEY`` env
    var (set inside a runner process), then the CLI's own host identity. On a
    developer machine that IS a host — a persisted ``~/.omnigent/config.yaml``
    ``host:`` section — that last fallback would leak the machine's host_id
    into requests, so any "no slice key on this call" assertion would flake
    depending on where the suite runs. Force the read-only lookup to ``None``
    and clear the routing settings so tests exercise only the host they name.

    ``autouse=True`` keeps the isolation on by default; tests that need a real
    host identity re-patch ``load_host_identity_if_present`` themselves.
    """
    monkeypatch.setattr(
        "omnigent.host.identity.load_host_identity_if_present",
        lambda *a, **k: None,
    )
    # One usable CPU: a foreground `host` leaves the zygote start to the (faked) host.
    monkeypatch.setattr("omnigent.inner._proc.usable_cpu_count", lambda: 1)
    monkeypatch.delenv("OMNIGENT_RUNNER_SLICE_KEY", raising=False)
    monkeypatch.delenv("OMNIGENT_HOST_SLICE_KEY_ENABLED", raising=False)
    monkeypatch.setattr("omnigent.session_host._session_hosts", {})
    # The last fallback, this machine's stored random key, reads as "client_key".
    monkeypatch.setattr("omnigent.routing_key.client_routing_key", lambda: "client_key")
