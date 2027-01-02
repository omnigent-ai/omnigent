"""Parent-side egress for the dormant builder; no activation caller exists yet.

A build gets the agent's own HTTP(S) filter and credential rewriting through an
endpoint of its own. Model access is not part of the grant, so a Claude role's
model-credential relay never carries build traffic.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from omnigent.inner.credential_proxy import CredentialRewriteRule, MtlsIdentityRule
from omnigent.inner.datamodel import EgressRuleEntry
from omnigent.inner.egress.controller import EgressProxyHandle, start_egress_proxy


@dataclass(frozen=True)
class BuildEgressGrant:
    """The agent's HTTP(S) authority, given to a build in its own namespace.

    :param rules: The agent's ``egress_rules``, e.g. ``("GET registry.example.com/**",)``.
    :param allow_private_destinations: The agent's private-destination opt-in.
    :param credential_rewrites: The agent's resolved credential-proxy rewrites.
    :param mtls_identities: The agent's parent-held mTLS client identities.
    :raises ValueError: When the profile has no egress filter; there is no fallback.
    """

    rules: tuple[EgressRuleEntry, ...]
    allow_private_destinations: bool = False
    credential_rewrites: tuple[CredentialRewriteRule, ...] = ()
    mtls_identities: tuple[MtlsIdentityRule, ...] = ()

    def __post_init__(self) -> None:
        if not self.rules:
            raise ValueError(
                "Docker builds need the agent's egress_rules filter; this profile has none, "
                "so the build is refused rather than run without one"
            )


def start_build_egress(grant: BuildEgressGrant, directory: Path) -> EgressProxyHandle:
    """Start the builder's authenticated endpoint in a parent-private directory.

    :param grant: Authority copied from the agent.
    :param directory: Existing directory that holds the socket and the CA copy.
    :returns: The running endpoint; the caller stops it.
    """
    # No model access and no model body transform: a filter with the agent's rewrites only.
    return start_egress_proxy(
        rules=grant.rules,
        tmpdir=directory,
        allow_private_destinations=grant.allow_private_destinations,
        require_auth=True,
        credential_rewrites=grant.credential_rewrites,
        mtls_identities=grant.mtls_identities,
    )
