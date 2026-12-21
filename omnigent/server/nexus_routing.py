"""Nexus routing uses execution-host capability reports, not server credentials."""

from collections.abc import Mapping, Sequence

from omnigent.nexus_auto import (
    NEXUS_AUTO_HARNESSES,
    NEXUS_AUTO_MODEL,
    canonical_nexus_harness,
    nexus_auto_family,
    nexus_auto_family_for_spec,
    spec_nexus_model_pin,
)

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


def spec_nexus_auto_eligible(
    spec: object | None,
    harness: str,
    *,
    runtime_config: Mapping[str, object] | None = None,
    model_override: str | None = None,
) -> bool:
    """Whether *spec* leaves *harness* on the session's effective Nexus binding.

    The execution-host report only qualifies the host's ambient provider
    default. A spec that pins its own auth, profile, connection, or Databricks
    model is a different provider binding and never becomes Nexus ``auto`` by
    inheritance; a pinned model is likewise never replaced by ``auto``. A saved
    session snapshot is authoritative when present.
    """
    canonical = canonical_nexus_harness(harness)
    if canonical not in NEXUS_NATIVE_HARNESSES or spec is None:
        return False
    from omnigent.models.model_override import is_databricks_model_id

    if model_override and is_databricks_model_id(model_override):
        return False
    executor = getattr(spec, "executor", None)
    auth = getattr(executor, "auth", None) if executor is not None else None
    config_map = getattr(executor, "config", None) if executor is not None else None
    profile = getattr(executor, "profile", None) if executor is not None else None
    if profile is None and isinstance(config_map, Mapping):
        profile = config_map.get("profile")
    connection = getattr(executor, "connection", None) if executor is not None else None
    if auth is not None or profile or connection:
        return False
    if spec_nexus_model_pin(spec) is not None:
        return False
    if runtime_config is not None:
        if not isinstance(runtime_config, Mapping):
            return False
        return nexus_auto_family_for_spec(spec, canonical, config=dict(runtime_config)) is not None
    return True
