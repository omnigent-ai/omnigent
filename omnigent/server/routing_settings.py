"""Smart Routing deployment settings, importable without the routing module.

:mod:`omnigent.server.smart_routing` imports the database layer, so the runner
builds its default :class:`~omnigent.runtime.caps.RuntimeCaps` from here: its
session init would otherwise import SQLAlchemy and every ORM model before its
first request. ``smart_routing`` re-exports these names.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from omnigent.util.reasoning_effort import ModelEffortCaps

DEFAULT_ROUTER_NAME = "task_v1"

# Catalog ids carry these prefixes; the router keys ids bare. A deployment with
# different ones sets ``routing.model_prefix``. Kept in sync with
# ``claude_model_vocabulary._CATALOG_PREFIXES``, which the hook path uses
# because it cannot read server config.
# The prefix a gateway model ROUTE carries (as opposed to a serving endpoint's
# ``databricks-`` prefix); also how a servable alias in ``smart_routing`` is spelled.
_MODEL_ROUTE_PREFIX = "system.ai."
MODEL_ID_PREFIXES: tuple[str, ...] = ("databricks-", _MODEL_ROUTE_PREFIX)


@dataclass(frozen=True)
class RoutingSettings:
    """Deployment routing knobs, parsed from the server ``routing:`` block.

    Hung on :attr:`~omnigent.runtime.caps.RuntimeCaps.routing_settings` so
    every consumer reads one value object instead of re-parsing config.

    The four table fields carry facts probed against ONE gateway's catalog. They
    are overridable so a managed deployment fronting a different menu configures
    it instead of forking this module; ``None`` on any of them keeps the
    module-level constant, which stays the single definition of the default.

    :param router_name: Router strategy to invoke, e.g. ``"task_v1"``.
    :param selection_model: Model the router should use for its own
        extraction call, sent as ``route_selector.config.model``. ``None``
        leaves the router's frozen default in place — which a workspace may
        not serve, making every ``routes:select`` 404 until one is pinned.
    :param model_prefixes: Prefixes this deployment's catalog attaches to
        model ids that the router keys bare; see :data:`MODEL_ID_PREFIXES`.
    :param menus: Scenario key (``cc`` / ``codex`` / ``both``) → the full arm
        menu the router requires when that scenario is inferred. ``None`` uses
        :data:`~omnigent.server.smart_routing.TASK_V1_MENUS` for ``task_v1`` and
        no menu for any other router.
    :param servable_aliases: Bare model id → the exact id this gateway serves
        it as, for models whose catalog spelling is not the served one.
        ``None`` uses :data:`~omnigent.server.smart_routing._SERVABLE_ALIASES`.
    :param current_generation_models: Harness family → the router's own current
        arms, offered as candidates so a routed arm resolves to its own
        endpoint. ``None`` uses :data:`~omnigent.server.smart_routing._CURRENT_GENERATION_MODELS`.
    :param model_effort_caps: Per-model reasoning-effort ceilings this
        gateway imposes. ``None`` uses
        :data:`~omnigent.util.reasoning_effort.DEFAULT_MODEL_EFFORT_CAPS`. The
        provider ladders themselves are not configurable — they are the wire
        APIs' own vocabularies, not a deployment fact.
    """

    router_name: str = DEFAULT_ROUTER_NAME
    selection_model: str | None = None
    model_prefixes: tuple[str, ...] = MODEL_ID_PREFIXES
    menus: Mapping[str, Sequence[str]] | None = None
    servable_aliases: Mapping[str, str] | None = None
    current_generation_models: Mapping[str, Sequence[str]] | None = None
    model_effort_caps: ModelEffortCaps | None = None
