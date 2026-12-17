"""Shared secret scanning for agent-written Factory text."""

from __future__ import annotations

import logging
from typing import Any

from omnigent.process_logging import redact_log_text_with_hits

logger = logging.getLogger(__name__)
REDACTED_TEXT = "[REDACTED]"
SCAN_FAILED_RULE = "scan_failed"


def scan_text(text: str, field: str, found: list[dict[str, Any]]) -> str:
    """Scan validated agent text, recording rule names without source values."""
    if not text:
        return text
    try:
        stored, rules = redact_log_text_with_hits(text)
    except Exception as exc:  # noqa: BLE001 — failed scanning must never persist source text
        logger.warning("Factory secret scan failed for %s: %s", field, type(exc).__name__)
        stored, rules = REDACTED_TEXT, (SCAN_FAILED_RULE,)
    if rules:
        found.append({"field": field, "rules": list(rules)})
    return stored


def log_stored_redactions(project_id: str, found: list[dict[str, Any]]) -> None:
    """Audit a committed write using only field identifiers and scanner rule names."""
    if found:
        logger.info("Stored redacted Factory text in project %s: %s", project_id, found)
