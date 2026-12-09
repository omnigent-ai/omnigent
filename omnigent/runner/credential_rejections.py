"""Detect a runner whose calls to the server keep failing on its credentials.

The state lives here, not in ``omnigent.runner._entry``, because a direct-spawned
runner runs that module as ``__main__`` while other runner code imports it by name.
"""

from __future__ import annotations

import enum
import threading
import time
from collections.abc import Callable

import httpx

# A runner whose server calls are all refused on credentials for this long stops,
# so its session reports the sign-in problem instead of going silent.
CREDENTIAL_REJECTION_WINDOW_S = 300.0
CREDENTIAL_REJECTION_MIN_FAILURES = 3


class CallOutcome(enum.Enum):
    """How one authenticated call to the server ended."""

    ACCEPTED = "accepted"
    # The server answered 401 or sent the call to its login flow.
    REFUSED = "refused"
    # The call needed a fresh token and none could be obtained.
    NO_TOKEN = "no_token"
    # A 403 may be a permission refusal for a valid credential.
    INCONCLUSIVE = "inconclusive"


def classify_response(response: httpx.Response) -> CallOutcome:
    """Return what ``response`` says about the credential it was sent with."""
    if response.status_code == 401:
        return CallOutcome.REFUSED
    if response.status_code == 403:
        return CallOutcome.INCONCLUSIVE
    if response.is_redirect:
        # The Databricks Apps front door sends an expired bearer to its OAuth login
        # flow: ``/oidc/`` is the provider mount, ``/.auth/`` its callback path.
        location = response.headers.get("location", "")
        if "/oidc/" in location or "/.auth/" in location:
            return CallOutcome.REFUSED
    return CallOutcome.ACCEPTED


class CredentialRejections:
    """Report once when every recent server call failed on credentials.

    Calls count only while the runner's tunnel is connected, and each connection
    starts a new window. During an outage a missing token says nothing about the
    sign-in, and the reconnect handles its own rejections.
    """

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        """
        :param clock: Monotonic clock in seconds.
        """
        self._clock = clock
        self._lock = threading.Lock()
        self._first_failure_at: float | None = None
        self._failure_count = 0
        self._on_rejected: Callable[[], None] | None = None
        self._tunnel_connection: Callable[[], int | None] = lambda: None
        self._failures_connection: int | None = None

    def watch(
        self,
        *,
        on_rejected: Callable[[], None],
        tunnel_connection: Callable[[], int | None],
    ) -> None:
        """Start reporting persistent rejection.

        :param on_rejected: Called once, from any thread, when the rejection persisted.
        :param tunnel_connection: Number of the runner's open tunnel connection, or
            ``None`` while it is disconnected.
        """
        with self._lock:
            self._first_failure_at = None
            self._failure_count = 0
            self._failures_connection = None
            self._on_rejected = on_rejected
            self._tunnel_connection = tunnel_connection

    def unwatch(self) -> None:
        """Stop reporting."""
        with self._lock:
            self._on_rejected = None

    def record(self, outcome: CallOutcome) -> None:
        """Record one call; an accepted call restarts the window."""
        with self._lock:
            if outcome is CallOutcome.ACCEPTED:
                self._first_failure_at = None
                self._failure_count = 0
                return
            connection = self._tunnel_connection()
            if outcome is CallOutcome.INCONCLUSIVE or connection is None:
                return
            now = self._clock()
            if self._first_failure_at is None or connection != self._failures_connection:
                self._first_failure_at = now
                self._failure_count = 0
                self._failures_connection = connection
            self._failure_count += 1
            callback = self._on_rejected
            if (
                callback is None
                or self._failure_count < CREDENTIAL_REJECTION_MIN_FAILURES
                or now - self._first_failure_at < CREDENTIAL_REJECTION_WINDOW_S
            ):
                return
            self._on_rejected = None
        callback()


tracker = CredentialRejections()
