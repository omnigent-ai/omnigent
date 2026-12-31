"""Project decisions use in-memory trusted inputs, without host state or transports."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from omnigent.entities import Project
from omnigent.factory.access import FactoryAuthority, FactoryCaller
from omnigent.factory.identity_store import LEAD_IDENTITY_UUID, ProjectIdentity
from omnigent.inner.datamodel import TcpEgressRoute
from omnigent.inner.egress.rules import parse_rule
from omnigent.planes.grant_decisions import (
    AccessAssessment,
    Capability,
    EnforcementEvidence,
    GrantActor,
    GrantApproval,
    GrantRefusal,
    GrantRequest,
    HttpCapability,
    LaunchIdentity,
    NamedTcpCapability,
    OwnerLimits,
    ProviderSnapshot,
    TrustedGrantContext,
    assess_access,
    decide_grant,
)
from omnigent.server.auth import LEVEL_COMMENT, LEVEL_EDIT, LEVEL_MANAGE, LEVEL_READ

NOW = datetime(2026, 1, 1, tzinfo=UTC)
SECOND = timedelta(seconds=1)
HTTP = HttpCapability((parse_rule("GET api.example.test:443/items/**"),))
TCP = NamedTcpCapability(TcpEgressRoute("database", "db.example.test", 5432))


def _actor(project: Project, role_id: str) -> GrantActor:
    session_id = f"session-{role_id}"
    role = ProjectIdentity(project.id, role_id, role_id, "", {}, session_id, None, 0, None)
    caller = FactoryCaller("owner@example.test", project, LEVEL_MANAGE, session_id)
    return GrantActor(caller, role)


@pytest.fixture
def capability() -> Capability:
    return HTTP


@pytest.fixture
def current(capability: Capability) -> TrustedGrantContext:
    project = Project("project", "Example", "owner@example.test", 0)
    requester = _actor(project, "worker")
    assert requester.role is not None
    limits = OwnerLimits(
        "owner@example.test",
        "limits-1",
        HTTP.rules,
        (TCP.route,),
        30 * SECOND,
        60 * SECOND,
        10 * SECOND,
    )
    return TrustedGrantContext(
        project,
        requester,
        requester.role,
        (_actor(project, LEAD_IDENTITY_UUID),),
        limits,
        ProviderSnapshot(
            LaunchIdentity("launch", "generation-1"), capability, 4, True, frozenset({"database"})
        ),
        NOW,
    )


@pytest.fixture
def grant_request(current: TrustedGrantContext, capability: Capability) -> GrantRequest:
    assert current.accountable_role.active_session_id is not None
    return GrantRequest(
        current.project.id,
        "grant",
        "request-1",
        current.requester.key,
        current.accountable_role.id,
        current.accountable_role.active_session_id,
        current.provider.launch,
        current.provider.version,
        current.limits.revision,
        capability,
        NOW,
        NOW + 30 * SECOND,
    )


def _approve(grant_request: GrantRequest, current: TrustedGrantContext) -> GrantApproval:
    approval = decide_grant(grant_request, current)
    assert isinstance(approval, GrantApproval)
    return approval


def _enforced(approval: GrantApproval, current: TrustedGrantContext) -> EnforcementEvidence:
    request = approval.request
    return EnforcementEvidence(
        request.project_id,
        request.grant_id,
        request.request_id,
        request.launch,
        request.capability,
        current.provider.version,
        "enforced",
        request.expires_at,
    )


@pytest.mark.parametrize("capability", [HTTP, TCP], ids=["http", "named-tcp"])
def test_approval_needs_independent_provider_confirmation(current, grant_request):
    assert assess_access(current, None) == AccessAssessment()
    approval = _approve(grant_request, current)
    assert approval.issuer.role_id == LEAD_IDENTITY_UUID
    assert approval.first_requested_at == NOW
    current = replace(current, latest=approval)
    pending = assess_access(current, None)
    assert pending.authorized and not pending.effective and not pending.provider_enforced
    assert not pending.revocation_complete
    # Approval and a sent command cannot advance the provider's conditional version.
    assert not assess_access(current, _enforced(approval, current)).effective
    current = replace(current, provider=replace(current.provider, version=5))
    observed = assess_access(current, _enforced(approval, current))
    assert observed.authorized and observed.provider_enforced and observed.effective
    unsupported = replace(current.provider, http_supported=False, tcp_names=frozenset())
    assert decide_grant(grant_request, replace(current, provider=unsupported)) == GrantRefusal(
        "unsupported_capability"
    )


def test_default_prefers_lead_and_explicit_choice_must_be_eligible(current, grant_request):
    alternate = _actor(current.project, "reviewer")
    current = replace(
        current,
        reviewers=(alternate, *current.reviewers),
        eligible_reviewer_ids=frozenset({"reviewer", LEAD_IDENTITY_UUID}),
    )
    assert _approve(grant_request, current).issuer.role_id == LEAD_IDENTITY_UUID
    selected = decide_grant(grant_request, current, reviewer_role_id="reviewer")
    assert isinstance(selected, GrantApproval) and selected.issuer == alternate.key
    assert decide_grant(grant_request, current, reviewer_role_id="unknown") == GrantRefusal(
        "no_independent_reviewer", requires_human=True
    )


@pytest.mark.parametrize(
    "fault",
    [
        "membership",
        "cap",
        "session",
        "project",
        "principal",
        "conflict",
        "ineligible",
        "self",
        "self_session",
        "accountable",
    ],
)
def test_reviewer_must_remain_independent_and_authorized(current, grant_request, fault):
    reviewer = current.reviewers[0]
    if fault == "membership":
        reviewer = replace(reviewer, caller=replace(reviewer.caller, level=LEVEL_READ))
    elif fault == "cap":
        reviewer = replace(reviewer, caller=replace(reviewer.caller, level_cap=LEVEL_EDIT))
    elif fault == "session":
        reviewer = replace(reviewer, role=replace(reviewer.role, active_session_id="replacement"))
    elif fault == "project":
        reviewer = replace(reviewer, role=replace(reviewer.role, project_id="other"))
    elif fault == "principal":
        reviewer = replace(
            reviewer, caller=replace(reviewer.caller, authority=FactoryAuthority(None))
        )
    elif fault == "conflict":
        current = replace(current, conflicted_role_ids=frozenset({LEAD_IDENTITY_UUID}))
    elif fault == "ineligible":
        current = replace(current, eligible_reviewer_ids=frozenset())
    elif fault == "self":
        reviewer = current.requester
        current = replace(current, eligible_reviewer_ids=frozenset({reviewer.role.id}))
    elif fault == "self_session":
        reviewer = replace(
            reviewer,
            caller=replace(reviewer.caller, source_session_id=current.requester.key.session_id),
            role=replace(reviewer.role, active_session_id=current.requester.key.session_id),
        )
    elif fault == "accountable":
        current = replace(current, accountable_role=reviewer.role)
        grant_request = replace(
            grant_request,
            accountable_role_id=reviewer.role.id,
            accountable_session_id=reviewer.role.active_session_id,
        )
    current = replace(current, reviewers=(reviewer,))
    assert decide_grant(grant_request, current) == GrantRefusal("no_independent_reviewer", True)


@pytest.mark.parametrize("subject", ["requester", "reviewer"])
@pytest.mark.parametrize(
    "level", [None, 999, LEVEL_COMMENT], ids=["missing", "unknown", "comment"]
)
def test_invalid_actor_levels_refuse_decisions_and_effective_access(
    current, grant_request, subject, level
):
    approval = _approve(grant_request, current)
    actor = current.requester if subject == "requester" else current.reviewers[0]
    actor = replace(actor, caller=replace(actor.caller, level=level))
    current = replace(
        current, **({"requester": actor} if subject == "requester" else {"reviewers": (actor,)})
    )
    reason = "authority_lost" if subject == "requester" else "no_independent_reviewer"
    assert decide_grant(grant_request, current) == GrantRefusal(reason, subject == "reviewer")
    current = replace(current, latest=approval, provider=replace(current.provider, version=5))
    assessment = assess_access(current, _enforced(approval, current))
    assert not assessment.authorized and not assessment.effective
    assert assessment.revoke is not None


def test_independent_alternate_can_review_when_lead_is_requester(current, grant_request):
    lead, alternate = current.reviewers[0], _actor(current.project, "reviewer")
    current = replace(
        current,
        requester=lead,
        accountable_role=lead.role,
        reviewers=(lead, alternate),
        eligible_reviewer_ids=frozenset({LEAD_IDENTITY_UUID, "reviewer"}),
    )
    grant_request = replace(
        grant_request,
        requester=lead.key,
        accountable_role_id=lead.role.id,
        accountable_session_id=lead.role.active_session_id,
    )
    assert _approve(grant_request, current).issuer == alternate.key


def test_credential_authority_is_distinct_from_turn_attribution(current, grant_request):
    reviewer = current.reviewers[0]
    reviewer = replace(
        reviewer,
        caller=replace(
            reviewer.caller,
            user_id="asker@example.test",
            authority=FactoryAuthority("owner@example.test"),
        ),
    )
    current = replace(current, reviewers=(reviewer,))
    assert _approve(grant_request, current).issuer.principal_id == "owner@example.test"
    person = GrantActor(replace(current.requester.caller, source_session_id=None))
    current = replace(current, requester=person)
    grant_request = replace(grant_request, requester=person.key)
    assert decide_grant(grant_request, current) == GrantRefusal("no_independent_reviewer", True)


@pytest.mark.parametrize(
    "fault,reason",
    [
        ("project", "stale_project_or_launch"),
        ("launch", "stale_project_or_launch"),
        ("generation", "stale_project_or_launch"),
        ("version", "stale_version"),
        ("requester_membership", "authority_lost"),
        ("requester_binding", "authority_lost"),
        ("accountable_binding", "authority_lost"),
        ("limits_revision", "stale_owner_limits"),
        ("owner", "stale_owner_limits"),
    ],
)
def test_decision_rechecks_current_context(current, grant_request, fault, reason):
    if fault == "project":
        grant_request = replace(grant_request, project_id="other")
    elif fault in ("launch", "generation"):
        launch = replace(
            current.provider.launch,
            **(
                {"launch_id": "replacement"}
                if fault == "launch"
                else {"generation": "generation-2"}
            ),
        )
        current = replace(current, provider=replace(current.provider, launch=launch))
    elif fault == "version":
        current = replace(current, provider=replace(current.provider, version=5))
    elif fault == "requester_membership":
        current = replace(
            current,
            requester=replace(
                current.requester, caller=replace(current.requester.caller, level=0)
            ),
        )
    elif fault == "requester_binding":
        current = replace(
            current,
            requester=replace(
                current.requester,
                role=replace(current.requester.role, active_session_id="replacement"),
            ),
        )
    elif fault == "accountable_binding":
        current = replace(
            current,
            accountable_role=replace(current.accountable_role, active_session_id="replacement"),
        )
    elif fault == "limits_revision":
        current = replace(current, limits=replace(current.limits, revision="limits-2"))
    elif fault == "owner":
        current = replace(current, limits=replace(current.limits, owner_id="other@example.test"))
    assert decide_grant(grant_request, current) == GrantRefusal(reason)


@pytest.mark.parametrize(
    "capability",
    [
        HttpCapability((parse_rule("* api.example.test:443/items/**"),)),
        HttpCapability((parse_rule("GET api.example.test:443/**"),)),
        HttpCapability((parse_rule("GET *.example.test:443/items/**"),)),
        HttpCapability((parse_rule("GET api.example.test:8443/items/**"),)),
        HttpCapability(()),
        NamedTcpCapability(replace(TCP.route, host="other.example.test")),
        NamedTcpCapability(replace(TCP.route, port=5433)),
        NamedTcpCapability(replace(TCP.route, allowed_cidrs=("10.0.0.0/8",))),
    ],
)
def test_scope_cannot_widen_even_when_capability_is_supported(current, grant_request, capability):
    result = decide_grant(replace(grant_request, capability=capability), current)
    assert result == GrantRefusal("outside_owner_limits", requires_human=True)
    assert current.limits.http_rules == HTTP.rules and current.limits.tcp_routes == (TCP.route,)


@pytest.mark.parametrize(
    "fault,reason",
    [
        ("future", "stale_request"),
        ("old", "stale_request"),
        ("expired", "stale_request"),
        ("duration", "outside_owner_limits"),
        ("disabled", "outside_owner_limits"),
    ],
)
def test_absolute_request_and_duration_bounds(current, grant_request, fault, reason):
    if fault == "future":
        grant_request = replace(grant_request, requested_at=NOW + SECOND)
    elif fault == "old":
        current = replace(current, now=NOW + 10 * SECOND)
    elif fault == "expired":
        current = replace(current, now=grant_request.expires_at)
    elif fault == "duration":
        grant_request = replace(grant_request, expires_at=grant_request.expires_at + SECOND)
    elif fault == "disabled":
        current = replace(current, limits=replace(current.limits, max_duration=timedelta(0)))
    assert decide_grant(grant_request, current) == GrantRefusal(
        reason, reason == "outside_owner_limits"
    )


def test_retry_does_not_extend_or_replace_the_conditional_intent(current, grant_request):
    approval = _approve(grant_request, current)
    current = replace(current, latest=approval, now=NOW + SECOND)
    assert decide_grant(grant_request, current) is approval
    assert approval.request.expires_at == NOW + 30 * SECOND
    assert approval.request.expected_version == 4
    assert decide_grant(grant_request, current, reviewer_role_id="other") == GrantRefusal(
        "retry_mismatch"
    )
    assert decide_grant(grant_request, replace(current, reviewers=())) == GrantRefusal(
        "issuer_lost"
    )
    newer = replace(current, provider=replace(current.provider, version=5))
    assert decide_grant(grant_request, newer) == GrantRefusal("stale_version")


def test_renewals_share_one_total_bound_and_consume_each_predecessor_once(current, grant_request):
    first = _approve(grant_request, current)
    current = replace(
        current, latest=first, now=NOW + 20 * SECOND, provider=replace(current.provider, version=5)
    )
    renewal = replace(
        grant_request,
        request_id="request-2",
        previous_request_id="request-1",
        requested_at=current.now,
        expires_at=NOW + 50 * SECOND,
        expected_version=5,
    )
    second = _approve(renewal, current)
    assert second.first_requested_at == first.first_requested_at
    current = replace(current, latest=second)
    assert decide_grant(renewal, current) is second
    duplicate = replace(renewal, request_id="duplicate", expires_at=NOW + 49 * SECOND)
    assert decide_grant(duplicate, current) == GrantRefusal("invalid_renewal")
    current = replace(
        current, now=NOW + 40 * SECOND, provider=replace(current.provider, version=6)
    )
    last = replace(
        renewal,
        request_id="request-3",
        previous_request_id="request-2",
        requested_at=current.now,
        expires_at=NOW + 60 * SECOND,
        expected_version=6,
    )
    assert _approve(last, current).first_requested_at == NOW
    assert decide_grant(replace(last, request_id="request-1"), current) == GrantRefusal(
        "invalid_renewal"
    )
    assert decide_grant(replace(last, expires_at=NOW + 61 * SECOND), current) == GrantRefusal(
        "outside_owner_limits", True
    )


@pytest.mark.parametrize(
    "fault",
    [
        "missing",
        "grant",
        "request_id",
        "no_extension",
        "expired",
        "issuer",
        "revoked",
        "accountable_role",
        "accountable_session",
        "accountable_role_and_session",
    ],
)
def test_invalid_renewals(current, grant_request, fault):
    first = _approve(grant_request, current)
    current = replace(current, latest=first, now=NOW + 20 * SECOND)
    renewal = replace(
        grant_request,
        request_id="request-2",
        previous_request_id="request-1",
        requested_at=current.now,
        expires_at=NOW + 50 * SECOND,
    )
    reason = "invalid_renewal"
    if fault == "missing":
        current = replace(current, latest=None)
        reason = "missing_predecessor"
    elif fault == "grant":
        renewal = replace(renewal, grant_id="other")
    elif fault == "request_id":
        renewal = replace(renewal, request_id="request-1")
    elif fault == "no_extension":
        renewal = replace(renewal, expires_at=first.request.expires_at)
    elif fault == "expired":
        current = replace(current, now=first.request.expires_at)
        renewal = replace(renewal, requested_at=current.now)
    elif fault == "issuer":
        current = replace(current, reviewers=())
    elif fault == "revoked":
        current = replace(current, revocation_requested=True)
        reason = "revoked_grant"
    elif fault.startswith("accountable_"):
        role = replace(
            current.accountable_role,
            id="other-role" if fault != "accountable_session" else current.accountable_role.id,
            active_session_id=(
                "other-session"
                if fault != "accountable_role"
                else current.accountable_role.active_session_id
            ),
        )
        current = replace(current, accountable_role=role)
        renewal = replace(
            renewal, accountable_role_id=role.id, accountable_session_id=role.active_session_id
        )
    assert decide_grant(renewal, current) == GrantRefusal(reason)


def test_renewal_cannot_switch_to_another_owner_allowed_capability(current, grant_request):
    first = _approve(grant_request, current)
    current = replace(current, latest=first, now=NOW + 20 * SECOND)
    renewal = replace(
        grant_request,
        request_id="request-2",
        previous_request_id="request-1",
        requested_at=current.now,
        expires_at=NOW + 50 * SECOND,
        capability=TCP if grant_request.capability == HTTP else HTTP,
    )
    current = replace(current, provider=replace(current.provider, capability=renewal.capability))
    assert decide_grant(renewal, current) == GrantRefusal("invalid_renewal")


@pytest.mark.parametrize(
    "fault",
    [
        "absent",
        "unknown",
        "project",
        "grant",
        "request",
        "launch",
        "generation",
        "scope",
        "version",
        "deadline",
    ],
)
def test_enforcement_requires_matching_fresh_evidence(current, grant_request, fault):
    approval = _approve(grant_request, current)
    current = replace(current, latest=approval, provider=replace(current.provider, version=5))
    evidence = _enforced(approval, current)
    if fault == "absent":
        evidence = None
    elif fault == "unknown":
        evidence = replace(evidence, state="unknown")
    elif fault in ("project", "grant", "request"):
        evidence = replace(evidence, **{f"{fault}_id": "other"})
    elif fault in ("launch", "generation"):
        launch = replace(
            evidence.launch,
            **({"launch_id": "other"} if fault == "launch" else {"generation": "other"}),
        )
        evidence = replace(evidence, launch=launch)
    elif fault == "scope":
        evidence = replace(evidence, capability=HttpCapability(()))
    elif fault == "version":
        evidence = replace(evidence, version=6)
    elif fault == "deadline":
        evidence = replace(evidence, expires_at=grant_request.expires_at + SECOND)
    assessment = assess_access(current, evidence)
    assert assessment.authorized and not assessment.effective and not assessment.provider_enforced
    assert not assessment.revocation_complete


@pytest.mark.parametrize("fault", ["issuer", "membership", "limits", "expiry", "revoke"])
def test_loss_of_authority_plans_only_this_grants_revocation(current, grant_request, fault):
    approval = _approve(grant_request, current)
    current = replace(current, latest=approval, provider=replace(current.provider, version=5))
    evidence = replace(_enforced(approval, current), independently_authorized=True)
    if fault == "issuer":
        current = replace(current, reviewers=())
    elif fault == "membership":
        current = replace(
            current,
            requester=replace(
                current.requester, caller=replace(current.requester.caller, level=0)
            ),
        )
    elif fault == "limits":
        current = replace(current, limits=replace(current.limits, max_total_duration=SECOND))
    elif fault == "expiry":
        current = replace(current, now=grant_request.expires_at)
    elif fault == "revoke":
        current = replace(current, revocation_requested=True)
    assessment = assess_access(current, evidence)
    assert (
        not assessment.authorized
        and not assessment.effective
        and not assessment.revocation_complete
    )
    assert assessment.independently_authorized
    assert assessment.provider_enforced == (fault != "expiry")
    intent = assessment.revoke
    assert intent is not None and intent.grant_id == grant_request.grant_id
    assert intent.project_id == grant_request.project_id
    assert intent.capability == grant_request.capability
    assert intent.expected_version == 5 and intent.launch == grant_request.launch
    assert assess_access(current, evidence).revoke == intent
    # A sent revoke, timeout, or unknown provider response proves no removal.
    assert not assess_access(current, None).revocation_complete
    assert not assess_access(current, replace(evidence, state="unknown")).revocation_complete
    current = replace(current, provider=replace(current.provider, version=6))
    removed = assess_access(
        current, replace(evidence, version=6, state="removed", expires_at=None)
    )
    assert removed.revocation_complete and removed.revoke is None
    assert removed.independently_authorized and not removed.effective


def test_relaunch_cannot_confirm_or_revoke_using_the_new_generation(current, grant_request):
    approval = _approve(grant_request, current)
    current = replace(current, latest=approval, provider=replace(current.provider, version=5))
    evidence = _enforced(approval, current)
    current = replace(
        current,
        provider=replace(
            current.provider, launch=replace(current.provider.launch, generation="generation-2")
        ),
    )
    assessment = assess_access(current, evidence)
    assert not assessment.authorized and not assessment.effective
    assert not assessment.revocation_complete and assessment.revoke is None


def test_conditional_version_is_bound_to_its_capability(current, grant_request):
    approval = _approve(grant_request, current)
    current = replace(current, latest=approval, provider=replace(current.provider, version=5))
    evidence = _enforced(approval, current)
    current = replace(
        current,
        provider=replace(
            current.provider, capability=TCP if grant_request.capability == HTTP else HTTP
        ),
    )
    assert decide_grant(grant_request, current) == GrantRefusal("stale_capability")
    assessment = assess_access(current, evidence)
    assert not assessment.effective and not assessment.revocation_complete
    assert assessment.revoke is None
