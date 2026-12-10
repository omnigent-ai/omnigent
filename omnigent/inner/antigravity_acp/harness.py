"""``harness: antigravity-acp`` wrap: the shared ACP wrap plus Antigravity's extension.

The command and argv come from the ``antigravity-acp`` row in
:data:`omnigent.acp_cli_harnesses.ACP_CLI_HARNESSES`, so the env contract is the
generic ``HARNESS_ACP_*`` one (see :mod:`omnigent.inner.acp_harness`).
"""

from __future__ import annotations

from fastapi import FastAPI

from omnigent.inner import acp_harness
from omnigent.inner.antigravity_acp import ANTIGRAVITY_ACP_EXTENSION


def create_app() -> FastAPI:
    """Build the app the runner serves for an ``antigravity-acp`` session."""
    return acp_harness.create_app(extension=ANTIGRAVITY_ACP_EXTENSION)
