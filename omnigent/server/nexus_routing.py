"""Nexus routing uses execution-host capability reports, not server credentials."""

from collections.abc import Mapping, Sequence

from omnigent.nexus_auto import NEXUS_AUTO_HARNESSES, NEXUS_AUTO_MODEL, nexus_auto_family

NEXUS_NATIVE_HARNESSES = NEXUS_AUTO_HARNESSES


def nexus_auto_harnesses(
    installed: Sequence[str], *, config: Mapping[str, object] | None = None
) -> tuple[str, ...]:
    """Qualify explicit local configuration; absent configuration fails closed."""
    if config is None:
        return ()
    return tuple(
        harness
        for harness in NEXUS_NATIVE_HARNESSES
        if harness in installed and nexus_auto_family(dict(config), harness) is not None
    )


def host_nexus_candidates(host: object) -> tuple[str, ...]:
    """Require an execution-host report and exact readiness for each candidate."""
    from omnigent.server.routes._sessions.common import get_server_host_registry

    registry = get_server_host_registry()
    host_id = getattr(host, "host_id", None)
    if registry is None or host_id is None or getattr(host, "status", None) != "online":
        return ()
    reported = registry.nexus_auto(host_id) or {}
    readiness = getattr(host, "configured_harnesses", None) or {}
    return tuple(
        harness
        for harness in NEXUS_NATIVE_HARNESSES
        if reported.get(harness) is True and readiness.get(harness) is True
    )


def nexus_launch_model(model_override: str | None) -> str:
    """An explicit model always wins over the default."""
    return model_override or NEXUS_AUTO_MODEL
