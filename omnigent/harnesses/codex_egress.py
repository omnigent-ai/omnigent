"""Name a Codex model-egress failure that Codex itself reports only as a retry.

Any connection-level failure, such as an expired or untrusted TLS certificate
or an egress proxy refusing the model route, makes Codex retry indefinitely
("Reconnecting... waiting for network") with no terminal turn event and no
cause in the notification. The launcher that started ``codex`` prints a
certificate cause to stderr; pairing the two lets a turn fail fast with the
real reason. Without one, a turn that only reconnects fails once it has done
so for :data:`CONNECTION_STALL_TIMEOUT_S`.
"""

from __future__ import annotations

import re
import time
from collections.abc import Mapping
from dataclasses import dataclass

from omnigent.harnesses.diagnostics import sanitize_diagnostic_text

CERTIFICATE_FAILURE_CODE = "model_endpoint_certificate_rejected"
MODEL_ENDPOINT_FAILURE_TITLE = "Codex can't reach its model endpoint"
CERTIFICATE_REMEDIATION = (
    "Renew the TLS certificate used to reach the model endpoint (on a Databricks "
    "laptop, run dbcert), then send your message again."
)
UNREACHABLE_FAILURE_CODE = "model_endpoint_unreachable"
UNREACHABLE_REMEDIATION = (
    "Check that this host can reach the model endpoint (network, proxy or egress "
    "rules), then send your message again."
)
# Long enough for a dropped VPN or Wi-Fi handoff to recover on Codex's own retries.
CONNECTION_STALL_TIMEOUT_S = 120.0
_EVIDENCE_LIMIT = 300

_CERTIFICATE_EXPIRED = re.compile(
    r"certificate[_ ]?(?:has[_ ]|is[_ ])?expired"
    r"|expired[_ /]*certificate"
    r"|peer certificate:\s*expired",
    re.IGNORECASE,
)
_CERTIFICATE_REJECTED = re.compile(
    r"certificate[_ ]verify[_ ]failed"
    r"|unable to get local issuer certificate"
    r"|self[- ]signed certificate"
    r"|invalid peer certificate"
    r"|unknown[_ ]?(?:ca|issuer)\b"
    r"|certificate[_ ](?:is[_ ])?(?:not[_ ]trusted|unknown|revoked|invalid|rejected|required)"
    r"|(?:bad|missing)[_ /]+certificate",
    re.IGNORECASE,
)
# Fallback for retry notifications without a structured ``httpStatusCode``.
_CONNECTION_FAILURE_FRAGMENTS = (
    "waiting for network",
    "connection failed",
    "error sending request",
    "error trying to connect",
    "connection refused",
    "connection reset",
    "failed to connect",
    "network is unreachable",
)
_NO_STATUS_FIELD = object()
# Codex tracing line: ``<ts>  WARN [span{..}:]* <target>: <message>``.
_TRACING_TARGET = re.compile(
    r"^\s*(?:\S+\s+)?(?:TRACE|DEBUG|INFO|WARN|ERROR)\s+(?:\w+\{[^}]*\}:)*\s*(?P<target>\w+(?:::\w+)*):\s"
)
_ANSI_ESCAPE = re.compile(r"\x1b\[[0-9;]*m")
# MCP-client targets: their TLS failures concern an MCP server, not the model endpoint.
_NON_MODEL_TARGET_PREFIXES = ("codex_mcp", "codex_rmcp_client", "rmcp")


@dataclass(frozen=True)
class CertificateFailure:
    """A TLS certificate failure a Codex launcher printed to stderr.

    :param evidence: The sanitized stderr line, e.g. ``"Failed to fetch safe
        flags from proxy: [SSL: SSLV3_ALERT_CERTIFICATE_EXPIRED] ssl/tls alert
        certificate expired (_ssl.c:2580)"``.
    :param expired: Whether the line names an expired certificate rather than
        another trust failure.
    """

    evidence: str
    expired: bool

    @property
    def cause(self) -> str:
        """:returns: e.g. ``"the TLS certificate has expired"``."""
        if self.expired:
            return "the TLS certificate has expired"
        return "the TLS certificate was rejected"


def detect_certificate_failure(text: str | None) -> CertificateFailure | None:
    """Return the TLS certificate failure a stderr line reports, if any.

    Only lines naming a certificate problem count; an expired token or a
    gateway 401 is an auth failure, not a transport one. Lines Codex's MCP
    client logs describe an MCP server's connection and never count.

    :param text: One stderr line.
    :returns: The failure, or ``None`` for ordinary output.
    """
    if not text:
        return None
    target = _TRACING_TARGET.match(_ANSI_ESCAPE.sub("", text))
    if target is not None and target.group("target").startswith(_NON_MODEL_TARGET_PREFIXES):
        return None
    expired = _CERTIFICATE_EXPIRED.search(text) is not None
    if not expired and _CERTIFICATE_REJECTED.search(text) is None:
        return None
    evidence = " ".join(sanitize_diagnostic_text(text).split())
    return CertificateFailure(evidence=evidence[:_EVIDENCE_LIMIT], expired=expired)


def _http_status_from_error_info(info: object) -> object:
    """Return ``codexErrorInfo``'s HTTP status, or :data:`_NO_STATUS_FIELD` when it has none."""
    if not isinstance(info, Mapping):
        return _NO_STATUS_FIELD
    if "httpStatusCode" in info:
        return info.get("httpStatusCode")
    for value in info.values():
        if isinstance(value, Mapping) and "httpStatusCode" in value:
            return value.get("httpStatusCode")
    return _NO_STATUS_FIELD


def is_connection_retry(params: Mapping[str, object]) -> bool:
    """Whether a Codex ``error`` notification retries a request that got no HTTP response.

    A retry whose ``codexErrorInfo`` carries an HTTP status reached the endpoint
    over TLS, so a certificate cannot be what blocks it; a null status (or, for
    older shapes, connection-failure wording) is connection-level.

    :param params: The notification params, which must carry ``willRetry``.
    :returns: ``True`` for a connection-level retry.
    """
    if params.get("willRetry") is not True:
        return False
    error = params.get("error")
    if not isinstance(error, Mapping):
        return False
    status = _http_status_from_error_info(error.get("codexErrorInfo"))
    if status is not _NO_STATUS_FIELD:
        return status is None
    return is_connection_failure_text(
        " ".join(str(error.get(key) or "") for key in ("message", "additionalDetails"))
    )


def is_connection_failure_text(text: str | None) -> bool:
    """Whether Codex error text describes a request that never reached the endpoint.

    :param text: Error text, e.g. ``"Connection failed: error sending request"``.
    :returns: ``True`` for connection-level wording.
    """
    lowered = (text or "").lower()
    return any(fragment in lowered for fragment in _CONNECTION_FAILURE_FRAGMENTS)


def _connection_retry_text(params: Mapping[str, object]) -> str:
    """:returns: e.g. ``"Reconnecting... waiting for network: Connection failed"``."""
    error = params.get("error")
    message = details = ""
    if isinstance(error, Mapping):
        message = str(error.get("message") or "").strip()
        details = str(error.get("additionalDetails") or "").strip()
    text = ": ".join(part for part in (message, details) if part) or "no detail reported"
    return " ".join(sanitize_diagnostic_text(text).split())[:_EVIDENCE_LIMIT]


def connection_retry_detail(params: Mapping[str, object]) -> str:
    """Describe a connection retry for the idle-watchdog failure reason.

    :param params: The ``error`` notification params.
    :returns: e.g. ``"Codex is reconnecting to its model endpoint (Reconnecting...
        waiting for network: Connection failed: error sending request)"``.
    """
    return f"Codex is reconnecting to its model endpoint ({_connection_retry_text(params)})"


def connection_stall_message(params: Mapping[str, object], *, model: str | None = None) -> str:
    """The user-facing cause for a turn that only reconnected until the stall timeout.

    :param params: The latest ``error`` retry notification params.
    :param model: The model the turn ran with, e.g. ``"gpt-5"``, or ``None``.
    :returns: e.g. ``"Codex could not connect to its model endpoint for gpt-5
        after retrying for 2 minutes (Reconnecting... waiting for network: ...)."``
    """
    target = f" for {model}" if model else ""
    minutes = round(CONNECTION_STALL_TIMEOUT_S / 60)
    window = f"{minutes} minute{'s' if minutes != 1 else ''}"
    return (
        f"Codex could not connect to its model endpoint{target} after retrying for {window} "
        f"({_connection_retry_text(params)})."
    )


def _event_turn_id(params: object) -> str | None:
    """:returns: The turn a notification belongs to, e.g. ``"turn_123"``, or ``None``."""
    if not isinstance(params, Mapping):
        return None
    turn = params.get("turn")
    turn_id = params.get("turnId") or (turn.get("id") if isinstance(turn, Mapping) else None)
    return turn_id if isinstance(turn_id, str) and turn_id else None


class ConnectionRetryStall:
    """How long one Codex turn has done nothing but retry connection failures.

    Only another event of that turn shows its endpoint answered; thread- or
    account-scoped notifications and other turns' events leave the run going.
    """

    def __init__(self) -> None:
        self._since: tuple[str | None, float] | None = None

    def reset(self) -> None:
        """Forget the current run of connection retries."""
        self._since = None

    def note_event(self, method: str | None, params: object) -> None:
        """Forget the run when the retrying turn sends anything but another connection retry.

        :param method: The notification method, e.g. ``"item/agentMessage/delta"``.
        :param params: Its params, e.g. ``{"turnId": "turn_123", "delta": "Hel"}``.
        """
        if self._since is None or _event_turn_id(params) != self._since[0]:
            return
        if method == "error" and isinstance(params, Mapping) and is_connection_retry(params):
            return
        self._since = None

    def outlasted(self, turn_id: str | None) -> bool:
        """Record a connection retry; return whether the run reached the timeout.

        :param turn_id: The retrying turn, e.g. ``"turn_123"``; a different turn
            starts a new run.
        :returns: ``True`` once this turn has only been reconnecting for
            :data:`CONNECTION_STALL_TIMEOUT_S`.
        """
        now = time.monotonic()
        if self._since is None or self._since[0] != turn_id:
            self._since = (turn_id, now)
            return False
        return now - self._since[1] >= CONNECTION_STALL_TIMEOUT_S


def certificate_failure_message(
    failure: CertificateFailure,
    *,
    model: str | None = None,
    codex_error: str | None = None,
) -> str:
    """The user-facing cause for a turn Codex could not get past a bad certificate.

    :param failure: The failure read off the launcher's stderr.
    :param model: The model the turn ran with, e.g. ``"gpt-5"``, or ``None``.
    :param codex_error: Codex's own failure text for the turn, kept alongside
        the certificate cause, or ``None``.
    :returns: e.g. ``"Codex could not connect to its model endpoint for gpt-5:
        the TLS certificate has expired (stderr: ...)."``
    """
    target = f" for {model}" if model else ""
    message = (
        f"Codex could not connect to its model endpoint{target}: "
        f"{failure.cause} (stderr: {failure.evidence})."
    )
    if codex_error:
        message = f"{message} Codex reported: {codex_error}"
    return message
