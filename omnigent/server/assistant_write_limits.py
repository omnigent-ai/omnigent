"""Bounds for Otto's write tools, shared by the runner's tool schemas and the server's routes.

Kept free of imports so the runner can read them without loading the server.
"""

from __future__ import annotations

PROJECT_NAME_MAX_CHARS = 100
TICKET_TITLE_MAX_CHARS = 160
TICKET_DESCRIPTION_MAX_CHARS = 3000
TICKET_LABELS_MAX = 20
LABEL_KEY_MAX_CHARS = 64
LABEL_VALUE_MAX_CHARS = 256
ID_MAX_CHARS = 200
SESSIONS_ARCHIVE_MAX = 20
