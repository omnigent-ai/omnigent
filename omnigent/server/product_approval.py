"""Product approval: a feature someone other than the owner asked for waits for a product OK.

Every ticket carries a ``kind`` label: ``fix``, ``perf``, ``ux`` or ``feature``. The
orchestrator sets it at dispatch and the Reviewer confirms or corrects it. A
``feature`` whose requester isn't the project owner lands only once a product
approver (the owner, plus the project's ``product_approvers`` config) has added
``product-ok`` themselves. Agents can never add it.
"""

from __future__ import annotations

import re
from collections.abc import Collection
from typing import Any

from omnigent.errors import ErrorCode, OmnigentError
from omnigent.server.board_readers import BOARD_READERS_CONFIG_KEY
from omnigent.server.reviewer_identities import REVIEWER_IDENTITIES_CONFIG_KEY

KIND_LABEL = "kind"
KINDS = ("fix", "perf", "ux", "feature")
FEATURE_KIND = "feature"
PRODUCT_OK_LABEL = "product-ok"
APPROVERS_CONFIG_KEY = "product_approvers"
# Project config keys only the owner may change, by hand.
OWNER_ONLY_CONFIG_KEYS = (
    "landing",
    APPROVERS_CONFIG_KEY,
    BOARD_READERS_CONFIG_KEY,
    REVIEWER_IDENTITIES_CONFIG_KEY,
)


def product_approvers(project: Any) -> set[str]:
    """The people whose own ``product-ok`` counts: the owner plus configured approvers."""
    config = getattr(project, "config", None) or {}
    configured = config.get(APPROVERS_CONFIG_KEY)
    approvers = {
        entry.strip()
        for entry in (configured if isinstance(configured, list) else [])
        if isinstance(entry, str) and entry.strip()
    }
    if project.user_id is not None:
        approvers.add(project.user_id)
    return approvers


def approver_list(project: Any) -> list[str]:
    """:func:`product_approvers` in a stable order to show people: the owner first."""
    others = sorted(product_approvers(project) - {project.user_id})
    return [project.user_id, *others] if project.user_id is not None else others


def approver_refusal(project: Any) -> str:
    """Why a non-approver can't add ``product-ok``, and how to become one."""
    owner = project.user_id or "the project owner"
    return (
        f"Only product approvers can add `{PRODUCT_OK_LABEL}`: "
        f"{', '.join(approver_list(project)) or 'none are set'}. "
        f"To approve, ask {owner} to add you under Product approvers in project settings"
    )


def ticket_kind(labels: list[dict[str, Any]] | None) -> str | None:
    for label in labels or []:
        if label.get("key") == KIND_LABEL:
            value = (label.get("value") or "").strip().lower()
            return value or None
    return None


def requested_by_owner(project: Any, ticket: dict[str, Any]) -> bool:
    return ticket.get("requested_by") == project.user_id


def product_gate_problem(project: Any, ticket: dict[str, Any]) -> str | None:
    """Why the ticket's kind blocks landing before any product OK, or None.

    The owner's own tickets are never gated. For anyone else the kind must be set,
    and a feature then needs ``product-ok``, which the caller checks.
    """
    if requested_by_owner(project, ticket):
        return None
    kind = ticket_kind(ticket.get("labels"))
    if kind not in KINDS:
        return (
            f"The ticket needs a `{KIND_LABEL}` label ({', '.join(KINDS)}) before it lands, "
            "since the owner didn't request it; the orchestrator or Reviewer sets it"
        )
    return None


def needs_product_ok(project: Any, ticket: dict[str, Any]) -> bool:
    return (
        not requested_by_owner(project, ticket)
        and ticket_kind(ticket.get("labels")) == FEATURE_KIND
    )


# Why a ticket's open ``needs-human`` ask is routed to the people it is.
REQUEST_PRODUCT_OK = "product-ok"
REQUEST_RISK_OK = "risk-ok"
REQUEST_OWNER = "owner"


def human_request_routing(
    project: Any, labels: list[dict[str, Any]] | None, requested_by: str | None = None
) -> tuple[str, set[str | None]]:
    """Who answers a ticket's ``needs-human`` ask, and why.

    A feature still missing ``product-ok`` waits on any product approver (the owner
    plus ``product_approvers``). A ``risk`` ticket still missing ``risk-ok`` also waits on
    any product approver (:func:`risk_ok_givers`). Every other ask waits on the owner.
    """
    keys = {label.get("key") for label in labels or []}
    ticket = {"labels": labels or [], "requested_by": requested_by}
    responders: set[str | None] = set()
    reason = REQUEST_OWNER
    if RISK_LABEL in keys and RISK_OK_LABEL not in keys:
        reason = REQUEST_RISK_OK
        responders |= risk_ok_givers(project)
    if needs_product_ok(project, ticket) and PRODUCT_OK_LABEL not in keys:
        reason = REQUEST_PRODUCT_OK
        responders |= {*product_approvers(project), project.user_id}
    return reason, responders or {project.user_id}


def is_plain_ask(
    _project: Any, labels: list[dict[str, Any]] | None, requested_by: str | None
) -> bool:
    """Whether a ``needs-human`` ask is a plain question rather than a sign-off.

    It is one when :func:`human_request_routing` routes it to nobody for a sign-off
    (no missing ``product-ok`` on a feature, no missing ``risk-ok``) and no
    ``owner-ok`` is owed.
    """
    keys = {label.get("key") for label in labels or []}
    if ticket_kind(labels) == FEATURE_KIND and PRODUCT_OK_LABEL not in keys:
        return False
    if RISK_LABEL in keys and RISK_OK_LABEL not in keys:
        return False
    return not owner_sign_off_pending(labels, requested_by)


# How people and agents write each sign-off's name.
_SIGN_OFF_NAMES = {
    PRODUCT_OK_LABEL: r"product[\s-]*ok|product\s+(?:approval|sign[\s-]*off)",
    "risk-ok": r"risk[\s-]*ok",
}
# Up to a few words within one clause: no sentence or clause break in between.
_SAME_CLAUSE = r"[^.,;:!?\n]{0,40}?"


def _sign_off_request(name: str) -> re.Pattern[str]:
    """Asking for the sign-off, not mentioning it: "add `product-ok`", "requesting risk-ok",
    "sign off on product-ok", "your risk-ok", "product-ok, please", "product-ok from you"
    or "can you risk-ok this"."""
    return re.compile(
        rf"\b(?:add|give|grant|set|apply|provide|requesting|request|sign\W*off\s+on)\b"
        rf"{_SAME_CLAUSE}(?:{name})"
        rf"|\byour\W{_SAME_CLAUSE}(?:{name})"
        rf"|(?:{name})[^.;:!?\n]{{0,20}}?\b(?:please|from\s+(?:you|one\s+of\s+you))\b"
        rf"|\b(?:you|please)\W+(?:{name})\W+(?:this|it|these|them)\b",
        re.I,
    )


def _sign_off_marker(name: str) -> re.Pattern[str]:
    """A ``needs-human`` value about the sign-off: "product-ok for X", "Needs product-ok",
    "Awaiting risk-ok" or "Aaron: waiting on product-ok", optionally after a "Name:" prefix."""
    return re.compile(
        r"^\W*(?:[^:\n]{1,40}:\s*)?"
        r"(?:(?:needs?|awaiting|waiting\s+(?:on|for)|requesting|request)\W+)?"
        rf"(?:{name})\b",
        re.I,
    )


_SIGN_OFF_REQUESTS = {key: _sign_off_request(name) for key, name in _SIGN_OFF_NAMES.items()}
_SIGN_OFF_MARKERS = {key: _sign_off_marker(name) for key, name in _SIGN_OFF_NAMES.items()}


def asks_for_sign_off(sign_offs: list[str], question: str | None, label: str | None) -> bool:
    """Whether an ask requests one of *sign_offs*, rather than mentioning it in passing.

    It does when its question or ``needs-human`` value asks someone to add the sign-off,
    or when the ``needs-human`` value is about the sign-off (:func:`_sign_off_marker`).
    """
    for key in sign_offs:
        request = _SIGN_OFF_REQUESTS.get(key)
        if request is None:
            continue
        if any(text and request.search(text) for text in (question, label)):
            return True
        if label and _SIGN_OFF_MARKERS[key].search(label):
            return True
    return False


def only_product_ok_owed(labels: list[dict[str, Any]] | None, requested_by: str | None) -> bool:
    """Whether a feature's missing ``product-ok`` is the only sign-off its ask could be for."""
    keys = {label.get("key") for label in labels or []}
    return (
        ticket_kind(labels) == FEATURE_KIND
        and PRODUCT_OK_LABEL not in keys
        and not (RISK_LABEL in keys and RISK_OK_LABEL not in keys)
        and not owner_sign_off_pending(labels, requested_by)
    )


# The owner's own sign-offs; mirrors the landing gate's labels.
RISK_LABEL = "risk"
RISK_OK_LABEL = "risk-ok"
OWNER_OK_LABEL = "owner-ok"


def owner_sign_off_pending(labels: list[dict[str, Any]] | None, requested_by: str | None) -> bool:
    """Whether the ticket still waits on a sign-off only the owner can give.

    That is ``owner-ok`` on an imported outside PR. ``risk-ok`` can also come from a
    product approver; see :func:`risk_ok_givers`.
    """
    from omnigent.server.github_pr_intake import is_outside_requester

    keys = {label.get("key") for label in labels or []}
    return is_outside_requester(requested_by) and OWNER_OK_LABEL not in keys


def pending_sign_offs(
    project: Any, labels: list[dict[str, Any]] | None, requested_by: str | None
) -> list[str]:
    """The sign-off labels a ticket still waits on: ``risk-ok``, ``product-ok``, ``owner-ok``."""
    from omnigent.server.github_pr_intake import is_outside_requester

    keys = {label.get("key") for label in labels or []}
    ticket = {"labels": labels or [], "requested_by": requested_by}
    pending = []
    if RISK_LABEL in keys and RISK_OK_LABEL not in keys:
        pending.append(RISK_OK_LABEL)
    if needs_product_ok(project, ticket) and PRODUCT_OK_LABEL not in keys:
        pending.append(PRODUCT_OK_LABEL)
    if is_outside_requester(requested_by) and OWNER_OK_LABEL not in keys:
        pending.append(OWNER_OK_LABEL)
    return pending


def risk_ok_givers(project: Any) -> set[str | None]:
    """Who may give ``risk-ok``: the owner and every product approver, on any ticket.

    A requester who is a product approver may sign off risk on their own ticket.
    """
    return {*product_approvers(project), project.user_id}


def risk_ok_refusal(project: Any) -> str:
    """Why a person can't give ``risk-ok``, and who can."""
    givers = sorted(giver for giver in risk_ok_givers(project) if giver)
    return f"Only the project owner or a product approver can add `{RISK_OK_LABEL}`" + (
        f": {', '.join(givers)}" if givers else ""
    )


def refuse_sign_offs_not_theirs(
    project: Any, user_id: str | None, changed: Collection[str]
) -> None:
    """Refuse the sign-offs in *changed* that *user_id* may not give or remove on *project*.

    ``product-ok`` is a product approver's, ``risk-ok`` the owner's or a product approver's, and
    ``owner-ok`` the owner's alone. Other labels in *changed* are left to the caller.

    :raises OmnigentError: ``FORBIDDEN`` for the first sign-off that isn't theirs.
    """
    if PRODUCT_OK_LABEL in changed and user_id not in product_approvers(project):
        raise OmnigentError(approver_refusal(project), code=ErrorCode.FORBIDDEN)
    if RISK_OK_LABEL in changed and user_id not in risk_ok_givers(project):
        raise OmnigentError(risk_ok_refusal(project), code=ErrorCode.FORBIDDEN)
    if OWNER_OK_LABEL in changed and project.user_id != user_id:
        raise OmnigentError(
            f"Only the project owner can set `{OWNER_OK_LABEL}`", code=ErrorCode.FORBIDDEN
        )


def pending_sign_off_approvers(
    project: Any, labels: list[dict[str, Any]] | None, requested_by: str | None
) -> list[dict[str, Any]]:
    """Each sign-off the ticket still owes, with who may give it, for the decision box.

    ``[{"key": "product-ok", "approvers": [...]}]``: product approvers for
    ``product-ok``, :func:`risk_ok_givers` for ``risk-ok``, the owner for ``owner-ok``.
    """
    givers = {
        PRODUCT_OK_LABEL: {*product_approvers(project), project.user_id},
        RISK_OK_LABEL: risk_ok_givers(project),
        OWNER_OK_LABEL: {project.user_id},
    }
    return [
        {"key": key, "approvers": sorted(user for user in givers[key] if user)}
        for key in pending_sign_offs(project, labels, requested_by)
    ]


def sign_offs_for(
    project: Any, ticket: dict[str, Any], viewer: str | None
) -> list[dict[str, Any]]:
    """The sign-off labels a ticket's open ``needs-human`` ask waits on that *viewer* may add.

    Each is ``{"key", "value"}`` as it would be added: ``risk-ok`` on a ``risk`` ticket for
    :func:`risk_ok_givers`, ``owner-ok`` (bound to the approved SHA) on an outside PR for the
    owner, and ``product-ok`` on another requester's feature for product approvers.
    """
    from omnigent.server.github_pr_intake import is_outside_requester

    labels = ticket.get("labels") or []
    values = {label.get("key"): label.get("value") for label in labels}
    if "needs-human" not in values:
        return []
    # Single-user servers have no user ID: there the one person is the owner.
    owner = viewer == project.user_id
    offers: list[dict[str, Any]] = []
    if RISK_LABEL in values and RISK_OK_LABEL not in values and viewer in risk_ok_givers(project):
        offers.append({"key": RISK_OK_LABEL, "value": None})
    if (
        needs_product_ok(project, ticket)
        and PRODUCT_OK_LABEL not in values
        and (owner or viewer in product_approvers(project))
    ):
        offers.append({"key": PRODUCT_OK_LABEL, "value": None})
    approved = values.get("approved")
    if (
        owner
        and is_outside_requester(ticket.get("requested_by"))
        and OWNER_OK_LABEL not in values
        and approved
    ):
        offers.append({"key": OWNER_OK_LABEL, "value": approved})
    return offers
