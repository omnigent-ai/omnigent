"""The single seam between core Omnigent and the optional ``omnigent-a2ui`` package.

A2UI is installed with the ``omnigent[a2ui]`` extra and turned on with the
server's ``a2ui`` feature; it is active only with both. Core modules reach the
package only through :func:`integration`, which imports it lazily.
"""

from __future__ import annotations

import functools
import importlib
import importlib.util
from types import ModuleType
from typing import Any

from omnigent.server.feature_flags import Feature

_PACKAGE = "omnigent_a2ui"


@functools.cache
def available() -> bool:
    """Whether the ``omnigent-a2ui`` package is installed."""
    return importlib.util.find_spec(_PACKAGE) is not None


def integration() -> ModuleType | None:
    """``omnigent_a2ui.integration``, or ``None`` when the package isn't installed."""
    if not available():
        return None
    return importlib.import_module(f"{_PACKAGE}.integration")


def active(feature_flags: Any) -> bool:
    """Whether A2UI is installed and the ``a2ui`` feature is on in ``feature_flags``."""
    return available() and feature_flags is not None and feature_flags.enabled(Feature.A2UI)


def enabled(app_state: Any) -> bool:
    """Whether the server whose ``app.state`` this is runs A2UI.

    True when its A2UI service is open and the ``a2ui`` feature is on, as
    ``app.state.a2ui_available`` reports; false on an app that never set it.
    """
    available = getattr(app_state, "a2ui_available", None)
    return available is not None and available()


def tool_names() -> frozenset[str]:
    """The ``sys_a2ui_*`` tool names, or none when the package isn't installed."""
    module = integration()
    return module.TOOL_NAMES if module is not None else frozenset()
