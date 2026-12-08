"""Kind ids eligible for the plain ticket filter column.

Labels outside the project's allowlist remain only in encrypted tags. Reading an
older label must never copy customer text into the plain column.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

DEFAULT_LANDING_KINDS = ("fix", "perf", "ux", "feature")
DEFAULT_KINDS = ("feature", "bug", "chore", "design", "docs", "ops", "fix", "perf", "ux")
_KIND_ID = re.compile(r"[a-z][a-z0-9_-]{0,63}")


def normalize_kind(value: str) -> str:
    """Canonical policy classification; indexing and raw labels retain their legacy spelling."""
    return value.strip().lower()


def is_kind_id(value: str) -> bool:
    """Whether a kind has the syntax required for a project-listed ID."""
    return _KIND_ID.fullmatch(value) is not None


def project_kinds(config: Mapping[str, Any]) -> frozenset[str]:
    """Effective validated kind IDs; invalid stored rules project no kind."""
    # The policy validator imports this module's identifier rules.
    from omnigent.factory.project_settings import factory_settings
    from omnigent.factory.work_rules import project_work_rules

    return frozenset(kind.id for kind in project_work_rules(factory_settings(config)).kinds)
