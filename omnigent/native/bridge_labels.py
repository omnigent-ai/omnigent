"""Session labels that tie a session to a native harness's running bridge.

Kept free of imports so server code can read them without loading the bridges,
which the request path must not import.
"""

from __future__ import annotations

CLAUDE_NATIVE_BRIDGE_ID_LABEL_KEY = "omnigent.claude_native.bridge_id"
CODEX_NATIVE_BRIDGE_ID_LABEL_KEY = "omnigent.codex_native.bridge_id"
