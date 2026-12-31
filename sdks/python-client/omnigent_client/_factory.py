"""Read a Factory project's stalled work and role sessions."""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any

import httpx

from ._errors import OmnigentError, raise_for_status, require_json_object, response_body
from ._http import project_url


class FactoryNamespace:
    """Project-scoped reads using the client's authentication and transport."""

    def __init__(self, http: httpx.AsyncClient, base_url: str) -> None:
        self._http = http
        self._base = base_url

    def iter_roles(self, project_id: str, *, page_size: int = 50) -> AsyncIterator[dict[str, Any]]:
        """Yield the project's roles with their caller-visible active sessions, if any."""
        return self._rows(
            project_url(self._base, project_id, "identities"),
            {"include_sessions": "true", "limit": page_size},
        )

    def iter_stalled_tickets(
        self, project_id: str, *, stage_id: str | None = None, page_size: int = 50
    ) -> AsyncIterator[dict[str, Any]]:
        """Yield unheld tickets past their stall deadline, optionally in a single stage.

        The page size bounds candidates examined per request. Recheck the ticket
        and its assignee before acting on this snapshot.
        """
        params: dict[str, str | int] = {"limit": page_size}
        if stage_id is not None:
            params["stage_id"] = stage_id
        return self._rows(project_url(self._base, project_id, "tickets", "stalled"), params)

    async def _rows(self, url: str, params: dict[str, str | int]) -> AsyncIterator[dict[str, Any]]:
        seen: set[str] = set()
        while True:
            response = await self._http.get(url, params=params)
            raise_for_status(response.status_code, response_body(response), response.headers)
            page = require_json_object(response, "Factory listing")
            rows = page.get("data")
            if (
                not isinstance(rows, list)
                or not all(isinstance(row, dict) for row in rows)
                or "next_cursor" not in page
            ):
                raise OmnigentError("Malformed Factory listing", response.status_code)
            cursor = page.get("next_cursor")
            if cursor is not None and (
                not isinstance(cursor, str) or not cursor or cursor in seen
            ):
                raise OmnigentError("Invalid Factory cursor", response.status_code)
            for row in rows:
                yield row
            # A completely filtered page may still have a continuation.
            if cursor is None:
                return
            seen.add(cursor)
            params["after"] = cursor
