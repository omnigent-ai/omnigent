"""Sign-off labels, who may give each, and the land gate they feed.

A sign-off is a label that lets a ticket go ahead:

- ``product-ok``, ``risk-ok`` and ``push-ok``: a person with Manager access or more,
  or their own Otto for them, never another agent;
- ``owner-ok``: the project's owner in person or by their own Otto, naming the commit
  it accepts;
- ``approved``: the owner in person, or the session of the identity the owner chose
  as the project's reviewer, naming the commit reviewed.

Adding a sign-off, or changing its value, gives it. Removing one needs only the
access to edit labels, since it can only hold a ticket back. The labels that decide
which sign-offs a ticket owes are guarded too: removing or changing ``risk`` needs
what ``risk-ok`` needs, or the reviewer's session, and setting, changing or removing
``kind`` needs a Manager in person, or the session of the router or the reviewer.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from omnigent.errors import ErrorCode, OmnigentError
from omnigent.factory.access import FactoryCaller
from omnigent.factory.stages import Stage
from omnigent.server.auth import LEVEL_MANAGE

NEEDS_HUMAN_LABEL = "needs-human"
KIND_LABEL = "kind"
KINDS = ("fix", "perf", "ux", "feature")
FEATURE_KIND = "feature"
RISK_LABEL = "risk"
RISK_OK_LABEL = "risk-ok"
PRODUCT_OK_LABEL = "product-ok"
PUSH_OK_LABEL = "push-ok"
OWNER_OK_LABEL = "owner-ok"
APPROVED_LABEL = "approved"
#: Sign-offs that answer an ask routed to the person who adds them.
GATE_LABELS = (RISK_OK_LABEL, PRODUCT_OK_LABEL, OWNER_OK_LABEL, PUSH_OK_LABEL)
MANAGER_SIGN_OFFS = frozenset({RISK_OK_LABEL, PRODUCT_OK_LABEL, PUSH_OK_LABEL})
SIGN_OFFS = (*GATE_LABELS, APPROVED_LABEL)
#: Requesters outside the project, such as the author of an imported pull request.
OUTSIDE_REQUESTER_PREFIX = "github:"
_SHA = re.compile(r"[0-9a-f]{40}")


def label_values(labels: Iterable[Mapping[str, Any]]) -> dict[str, str]:
    """Each label's value by key; a bare label's value is ``""``."""
    return {str(label.get("key")): str(label.get("value") or "") for label in labels}


def is_outside_requester(requested_by: str | None) -> bool:
    return bool(requested_by) and str(requested_by).startswith(OUTSIDE_REQUESTER_PREFIX)


def _needs_product_ok(
    values: Mapping[str, str], requested_by: str | None, owner: str | None
) -> bool:
    """Another requester's feature lands only with a Manager's ``product-ok``."""
    return requested_by != owner and values.get(KIND_LABEL, "").strip().lower() == FEATURE_KIND


def pending_sign_offs(
    labels: Iterable[Mapping[str, Any]], *, requested_by: str | None, owner: str | None
) -> list[str]:
    """The sign-offs a ticket still owes, in :data:`GATE_LABELS` order."""
    values = label_values(labels)
    pending: list[str] = []
    if RISK_LABEL in values and RISK_OK_LABEL not in values:
        pending.append(RISK_OK_LABEL)
    if _needs_product_ok(values, requested_by, owner) and PRODUCT_OK_LABEL not in values:
        pending.append(PRODUCT_OK_LABEL)
    if is_outside_requester(requested_by) and OWNER_OK_LABEL not in values:
        pending.append(OWNER_OK_LABEL)
    return pending


def _forbidden(message: str) -> OmnigentError:
    return OmnigentError(message, code=ErrorCode.FORBIDDEN)


def given_sign_offs(
    caller: FactoryCaller,
    before: Iterable[Mapping[str, Any]],
    after: Iterable[Mapping[str, Any]],
    *,
    from_reviewer: bool = False,
    from_router: bool = False,
) -> list[str]:
    """The sign-offs *caller* gives by changing a ticket's labels from *before* to *after*.

    :param from_reviewer: The caller's verified session works as the identity the
        owner chose as the project's reviewer.
    :param from_router: The caller's verified session works as the identity that
        receives the project's routed events, by default its Lead.
    :raises OmnigentError: ``FORBIDDEN`` for a sign-off, or a change to ``risk`` or
        ``kind``, that isn't the caller's to make; ``INVALID_INPUT`` for ``owner-ok``
        or ``approved`` without a full commit.
    """
    old, new = label_values(before), label_values(after)
    given = [key for key in SIGN_OFFS if key in new and new[key] != old.get(key)]
    person = caller.source_session_id is None
    # The person's own Otto gives their sign-offs at their level; it is still an agent for
    # risk, kind and approved.
    signer = person or caller.assistant
    manager = person and caller.level >= LEVEL_MANAGE
    # The project's own agents act for the owner, so their sessions run at its level.
    reviewer = from_reviewer and caller.is_owner
    if RISK_LABEL in old and new.get(RISK_LABEL) != old[RISK_LABEL] and not (manager or reviewer):
        raise _forbidden(
            f"Only the project owner, a Manager or the reviewer can remove or change {RISK_LABEL}"
        )
    if new.get(KIND_LABEL) != old.get(KIND_LABEL) and not (
        manager or reviewer or (from_router and caller.is_owner)
    ):
        raise _forbidden(
            f"Only the project owner, a Manager, the Lead or the reviewer can set {KIND_LABEL}"
        )
    for key in given:
        if key in MANAGER_SIGN_OFFS:
            if not signer:
                raise _forbidden(f"Only a person can add {key}, not an agent")
            if caller.level < LEVEL_MANAGE:
                raise _forbidden(f"Only the project owner or a Manager can add {key}")
        elif key == OWNER_OK_LABEL and not (caller.is_owner and signer):
            raise _forbidden(f"Only the project owner, in person, can add {key}")
        elif key == APPROVED_LABEL and not ((caller.is_owner and person) or reviewer):
            raise _forbidden(f"Only the project owner or its reviewer can set {key}")
        if key in (OWNER_OK_LABEL, APPROVED_LABEL) and not _SHA.fullmatch(new[key]):
            raise OmnigentError(
                f"{key} must be the full 40-character lowercase commit SHA",
                code=ErrorCode.INVALID_INPUT,
            )
    return given


@dataclass(frozen=True)
class LandDecision:
    """Whether a ticket may land, and every reason it may not."""

    may_land: bool
    reasons: tuple[str, ...]


def land_gate(
    labels: Iterable[Mapping[str, Any]],
    *,
    stage: Stage | None,
    requested_by: str | None,
    owner: str | None,
    sha: str | None = None,
) -> LandDecision:
    """Whether a ticket with *labels*, in *stage*, may land commit *sha* (or its approved one).

    The labels are trusted as written, since each write checks who gives a sign-off.
    """
    values = label_values(labels)
    approved = values.get(APPROVED_LABEL)
    commit = sha or approved
    reasons: list[str] = []
    if stage is None:
        reasons.append("The ticket's stage isn't one of the project's stages")
    elif stage.is_complete:
        reasons.append("The ticket is already complete")
    if NEEDS_HUMAN_LABEL in values:
        reasons.append(f"The ticket is waiting on a person ({NEEDS_HUMAN_LABEL})")
    if not approved:
        reasons.append(
            f"It isn't approved: the reviewer or the owner sets {APPROVED_LABEL} "
            "to the commit reviewed"
        )
    elif sha is not None and approved != sha:
        reasons.append(f"{APPROVED_LABEL} names {approved[:12]}, not {sha[:12]}")
    if RISK_LABEL in values and RISK_OK_LABEL not in values:
        reasons.append(
            f"It has {RISK_LABEL}: {values[RISK_LABEL]}; a Manager must add {RISK_OK_LABEL}"
        )
    if requested_by != owner:
        kind = values.get(KIND_LABEL, "").strip().lower()
        if kind not in KINDS:
            reasons.append(
                f"The owner didn't request it, so it needs a {KIND_LABEL} label "
                f"({', '.join(KINDS)})"
            )
        elif kind == FEATURE_KIND and PRODUCT_OK_LABEL not in values:
            reasons.append(
                f"It's a feature someone other than the owner requested; a Manager must "
                f"add {PRODUCT_OK_LABEL}"
            )
    if is_outside_requester(requested_by) and (not commit or values.get(OWNER_OK_LABEL) != commit):
        reasons.append(
            f"It came from outside the project ({requested_by}); the owner must set "
            f"{OWNER_OK_LABEL} to the commit that lands"
        )
    return LandDecision(not reasons, tuple(reasons))
