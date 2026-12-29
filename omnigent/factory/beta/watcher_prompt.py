"""The prompt a connection's watcher saves: its header, then its instructions.

Every connection's watcher prompt shares the steps below word for word, so the
providers' instructions differ only where the providers do.
"""

from __future__ import annotations

import json
from typing import Any

from omnigent.factory.managed_tasks import watcher_header

#: Minutes between a watcher's polls; its first run searches this far back.
WATCHER_INTERVAL_MINUTES = 60
#: Most items a rule's watcher forwards per run.
RULE_FORWARDS_PER_RUN = 20

PRIVATE_CONTINUATION = (
    "Every run continues this private manager. Never create a Lead, router, task session or "
    "per-thread worker."
)
FIRST_RUN = (
    "Note the current UTC time before searching. "
    f"On the first run search the past {WATCHER_INTERVAL_MINUTES} minutes."
)
SESSION_TOOLS = (
    "sys_session_get_info, sys_session_get_history and sys_session_message. If any are "
    "unavailable, report it and keep the previous watermark."
)
FORWARD_TO_LEAD = (
    'Forward only to sys_session_message with session_id "lead". The server resolves '
    "the live project router. Never discover or store its session ID."
)
NO_RESEND = (
    "Never resend an accepted or uncertain delivery. Mark uncertain delivery as "
    "DELIVERY_PENDING with title and target."
)


def trigger_fingerprint(config: dict[str, Any], body: str) -> str:
    """Match triggerTemplates.ts's cyrb53 edit detection, including UTF-16 code units."""
    text = (json.dumps(config, separators=(",", ":"), ensure_ascii=False) + "\n" + body).encode(
        "utf-16-le"
    )
    h1, h2 = 0xDEADBEEF, 0x41C6CE57
    for offset in range(0, len(text), 2):
        code = int.from_bytes(text[offset : offset + 2], "little")
        h1 = ((h1 ^ code) * 2654435761) & 0xFFFFFFFF
        h2 = ((h2 ^ code) * 1597334677) & 0xFFFFFFFF
    h1 = (((h1 ^ (h1 >> 16)) * 2246822507) ^ ((h2 ^ (h2 >> 13)) * 3266489909)) & 0xFFFFFFFF
    h2 = (((h2 ^ (h2 >> 16)) * 2246822507) ^ ((h1 ^ (h1 >> 13)) * 3266489909)) & 0xFFFFFFFF
    return f"{((h2 & 2097151) << 32) + h1:014x}"


def watcher_prompt(config: dict[str, Any], body: str) -> str:
    """A watcher's saved prompt: its header, fingerprinted as the templates do, then *body*."""
    config["fingerprint"] = trigger_fingerprint(config, body)
    return watcher_header(config) + body
