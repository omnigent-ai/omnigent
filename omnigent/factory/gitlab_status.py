"""Anonymous GitLab MR status for Factory, never using server or execution-host tokens.

Only GitLab.com and OMNIGENT_GIT_PROVIDER_GITLAB_HOSTS are fetched. Private MRs
stay unavailable until a separate caller-owned credential path exists. CLI login
and GITLAB_TOKEN are deliberately unrelated to these server-side public reads.
"""

from __future__ import annotations

import asyncio
import json
import re
import time
from collections.abc import Sequence
from typing import Any
from urllib.parse import quote, urlsplit

import httpx
from cachetools import LRUCache

from omnigent.db.workspace_cache import WorkspaceScopedCache
from omnigent.git_providers import EnvInstances, ParsedPullRequest
from omnigent.git_providers.gitlab import GitLabProvider, instance_authority
from omnigent.util.tls import client_ssl_context

_CACHE_TTL_S = 300.0
_TIMEOUT_S = 6.0
_DEADLINE_S = 15.0
_MAX_RESPONSE_BYTES = 256 * 1024
_MR_PATH = re.compile(r"/.+/-/merge_requests/[1-9][0-9]*(?:/.*)?$")
_STATES = {"opened": "OPEN", "locked": "OPEN", "merged": "MERGED", "closed": "CLOSED"}
_PIPELINE_STATES = frozenset(
    {
        "created",
        "waiting_for_resource",
        "preparing",
        "pending",
        "running",
        "success",
        "failed",
        "canceled",
        "skipped",
        "manual",
        "scheduled",
    }
)
_cache: WorkspaceScopedCache[str, tuple[float, dict[str, Any]]] = WorkspaceScopedCache(
    lambda: LRUCache(maxsize=4096)
)


def _unavailable(url: str, reason: str) -> dict[str, Any]:
    return {"url": url, "availability": "unavailable", "reason": reason}


async def _read(
    client: httpx.AsyncClient, url: str, reference: ParsedPullRequest
) -> dict[str, Any]:
    endpoint = (
        f"https://{reference.host}/api/v4/projects/{quote(reference.repository, safe='')}"
        f"/merge_requests/{reference.number}"
    )
    try:
        async with client.stream(
            "GET", endpoint, headers={"Accept": "application/json"}
        ) as response:
            if response.status_code in (401, 403, 404):
                return _unavailable(url, "inaccessible")
            if response.status_code == 429:
                return _unavailable(url, "rate_limited")
            if response.status_code != 200:
                return _unavailable(url, "provider_error")
            body = bytearray()
            async for chunk in response.aiter_bytes():
                if len(body) + len(chunk) > _MAX_RESPONSE_BYTES:
                    return _unavailable(url, "provider_error")
                body.extend(chunk)
        mr = json.loads(body)
        if (
            not isinstance(mr, dict)
            or type(mr.get("iid")) is not int
            or mr["iid"] != reference.number
            or mr.get("web_url", "").lower() != reference.url.lower()
            or mr.get("state") not in _STATES
        ):
            return _unavailable(url, "provider_error")
        pipeline = mr.get("head_pipeline")
        pipeline_status = pipeline.get("status") if isinstance(pipeline, dict) else None
        return {
            "url": url,
            "availability": "available",
            "state": _STATES[mr["state"]],
            "is_draft": bool(mr.get("draft") or mr.get("work_in_progress")),
            "merge_state_status": None,
            "checks_supported": False,
            "checks": {"failing": 0, "pending": 0, "total": 0},
            "pipeline": (
                {"status": pipeline_status if pipeline_status in _PIPELINE_STATES else "unknown"}
                if isinstance(pipeline, dict)
                else None
            ),
        }
    except (httpx.TimeoutException, TimeoutError):
        return _unavailable(url, "timeout")
    except (httpx.HTTPError, ValueError, TypeError, AttributeError, RecursionError):
        return _unavailable(url, "provider_error")


async def pull_request_statuses(urls: Sequence[str]) -> list[dict[str, Any]]:
    """Read configured GitLab links anonymously, with isolated failures and a shared deadline.

    Public cache entries are workspace/authority/MR scoped and never contain an
    authenticated result. Host configuration is checked before every cache lookup.
    Unsupported MR hosts are reported locally without any outbound request.
    """
    configured = {"gitlab.com", *EnvInstances().hosts_for("gitlab")}
    allowed = {host for value in configured if (host := instance_authority(value))}
    provider = GitLabProvider()
    statuses: dict[str, dict[str, Any]] = {}
    slots = asyncio.Semaphore(4)

    async def read(client: httpx.AsyncClient, url: str) -> None:
        try:
            parsed = urlsplit(url)
            if not _MR_PATH.fullmatch(parsed.path):
                return
            host = instance_authority(f"{parsed.scheme}://{parsed.netloc}")
        except ValueError:
            return
        if host not in allowed:
            statuses[url] = _unavailable(url, "unsupported_host")
            return
        reference = provider.parse_pr_url(url, EnvInstances())
        if reference is None:
            statuses[url] = _unavailable(url, "provider_error")
            return
        cached = _cache.get(reference.url)
        if cached is not None and cached[0] > time.monotonic():
            statuses[url] = {**cached[1], "url": url}
            return
        # Set the timeout result before waiting so unfinished links survive batch cancellation.
        statuses[url] = _unavailable(url, "timeout")
        async with slots:
            result = await _read(client, url, reference)
        statuses[url] = result
        if result.get("availability") == "available" or result.get("reason") == "inaccessible":
            _cache[reference.url] = (time.monotonic() + _CACHE_TTL_S, result)

    async with httpx.AsyncClient(
        timeout=_TIMEOUT_S, follow_redirects=False, verify=client_ssl_context()
    ) as client:
        try:
            async with asyncio.timeout(_DEADLINE_S), asyncio.TaskGroup() as tasks:
                for url in urls:
                    tasks.create_task(read(client, url))
        except TimeoutError:
            pass
    return [statuses[url] for url in urls if url in statuses]
