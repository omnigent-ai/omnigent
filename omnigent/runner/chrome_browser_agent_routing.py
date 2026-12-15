"""Decide whether an agent's ``browser_*`` tools drive the host-owned Chrome.

:func:`host_chrome_browser_enabled` is the one decision: the tool schemas and the
dispatch both ask it. The server's answer comes from a read of ``/v1/info`` per
connection and from the answer the server stamps on every message it sends the
runner; while it's on, it's read again at most every 30 seconds (on an action, or
on a timer while a tab is watched). An answer of off also stops the tab watches.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Mapping
from typing import Final
from urllib.parse import quote

import httpx

from omnigent.runner.chrome_browser import configured_cdp_url, configured_state_file
from omnigent.runner.chrome_browser_agent_watch import close_tab_watches, has_tab_watches
from omnigent.runner.chrome_browser_state import host_chrome_turned_off
from omnigent.runner.journal_tools import record_server_features, server_features_all_on
from omnigent.server.feature_flags import Feature
from omnigent.tools.browser_agent_tools import (
    BROWSER_AGENT_TOOLS_LABEL,
    BrowserAgentToolsMode,
    browser_agent_tools_mode,
)

_logger = logging.getLogger(__name__)

# Harnesses that register their tools once, when the session's process starts, so a
# routing change could never reach them; their browser tools stay on the desktop app.
DESKTOP_BROWSER_ONLY_HARNESSES: Final[frozenset[str]] = frozenset({"pi-native"})
# After a failed read of the server's flags, how long "off" stands before reading again.
_FAILED_READ_RETRY_S: Final[float] = 30.0
# While on, how stale the answer may get before an action, or the timer that runs
# only while a tab is watched, reads it again: a live provider turning it off is
# heard within this, and nothing reads while it's off or nothing is watched.
_LIVE_RECHECK_S: Final[float] = 30.0
_flag_watchdog: asyncio.Task[None] | None = None
_LABEL_LOOKUP_S: Final[float] = 5.0
_FLAGS: Final[tuple[str, str]] = (
    Feature.CHROME_BROWSER.value,
    Feature.CHROME_BROWSER_AGENT_TOOLS.value,
)


def host_chrome_configured(environ: Mapping[str, str] | None = None) -> bool:
    """
    Whether this runner's host owns a Chrome that is on: its DevTools address and
    state file are set, and the host hasn't turned that Chrome off since.
    """
    state_file = configured_state_file(environ)
    return (
        configured_cdp_url(environ) is not None
        and state_file is not None
        and not host_chrome_turned_off(state_file)
    )


def agent_network_restricted(agent_spec: object) -> bool:
    """
    Whether the agent's sandbox limits its network, which the host's Chrome would get around.

    :param agent_spec: The session's agent spec.
    :returns: ``True`` when ``os_env.sandbox`` turns the network off or enforces
        any network policy (egress rules, TCP routes, an SSH broker).
    """
    sandbox = getattr(getattr(agent_spec, "os_env", None), "sandbox", None)
    if sandbox is None:
        return False
    return not getattr(sandbox, "allow_network", True) or bool(
        getattr(sandbox, "requires_network_enforcement", True)
    )


async def host_chrome_browser_enabled(
    server_client: httpx.AsyncClient | None,
    agent_spec: object = None,
    *,
    harness: str | None = None,
) -> bool:
    """
    Whether the agent's browser tools drive the host's Chrome instead of the desktop app.

    Read at each call, so a host that starts or stops owning Chrome takes effect at
    once. Without a host-owned Chrome it does no I/O.

    :param server_client: The runner's server client, which reports the feature.
    :param agent_spec: The session's agent spec. Without one (it couldn't be
        resolved), or with a sandbox that limits the network, the agent stays on
        the desktop app's browser.
    :param harness: The harness the session runs, when known; one in
        :data:`DESKTOP_BROWSER_ONLY_HARNESSES` stays on the desktop app's browser.
    """
    if not host_chrome_configured():
        await stop_host_chrome_watches()
        return False
    if harness in DESKTOP_BROWSER_ONLY_HARNESSES:
        return False
    if agent_spec is None or agent_network_restricted(agent_spec):
        return False
    enabled = await _flags_on(server_client)
    if not enabled:
        await stop_host_chrome_watches()
    return enabled


async def mac_chrome_eligible(
    server_client: httpx.AsyncClient | None,
    agent_spec: object = None,
    *,
    harness: str | None = None,
) -> bool:
    """
    Whether to mark a desktop browser action eligible for the owner's Mac Chrome.

    Asked only for an action going to the desktop, after host Chrome routing wasn't
    taken, so a host that owns a Chrome its agents don't drive still qualifies. The
    owner's bound desktop may then run it in Chrome on their Mac, signed in as them,
    instead of the desktop app's embedded browser; the server honours the mark only
    from the session's own runner. Gated on ``chrome_browser`` alone: the desktop
    enforces its URL policy on the Mac, so the host Chrome's
    ``chrome_browser_agent_tools`` hold-back doesn't apply. The first answer comes from
    ``/v1/info``; after that, the server's stamp on each turn and session start
    (:func:`record_chrome_browser_answer`) carries a live flip, with no polling.

    :param server_client: The runner's server client, which reports the feature.
    :param agent_spec: The session's agent spec; without one, or with a sandbox that
        limits the network (which the owner's Chrome would get around), it isn't eligible.
    :param harness: The harness the session runs; one in
        :data:`DESKTOP_BROWSER_ONLY_HARNESSES` isn't eligible.
    """
    if harness in DESKTOP_BROWSER_ONLY_HARNESSES:
        return False
    if agent_spec is None or agent_network_restricted(agent_spec):
        return False
    # Read once per connection; a failed read counts as off and is retried after
    # _FAILED_READ_RETRY_S. A successful answer, on or off, is never re-read here: the
    # server's stamps keep it current, so nothing polls ``/v1/info`` for it.
    return await server_features_all_on(
        server_client,
        (Feature.CHROME_BROWSER.value,),
        keep_last_on_failure=False,
        retry_failed_after_s=_FAILED_READ_RETRY_S,
    )


async def _flags_on(server_client: httpx.AsyncClient | None) -> bool:
    # A failed read counts as off: an unknown answer must not route agents here.
    return await server_features_all_on(
        server_client,
        _FLAGS,
        keep_last_on_failure=False,
        retry_failed_after_s=_FAILED_READ_RETRY_S,
        recheck_on_after_s=_LIVE_RECHECK_S,
    )


def watch_the_flag(server_client: httpx.AsyncClient | None) -> None:
    """
    While any tab is watched, re-check the flags every :data:`_LIVE_RECHECK_S` and
    stop the watches once they're off. Started after an action; ends with the watches.
    """
    global _flag_watchdog
    if server_client is None or not has_tab_watches():
        return
    if _flag_watchdog is not None and not _flag_watchdog.done():
        return
    _flag_watchdog = asyncio.create_task(_flag_watchdog_loop(server_client))


async def _flag_watchdog_loop(server_client: httpx.AsyncClient) -> None:
    while has_tab_watches():
        await asyncio.sleep(_LIVE_RECHECK_S)
        if has_tab_watches() and not await _flags_on(server_client):
            await stop_host_chrome_watches()


async def session_browser_mode(
    server_client: httpx.AsyncClient | None, session_id: str
) -> BrowserAgentToolsMode:
    """
    The session's browser-tools mode, from its label; a failed lookup counts as restricted.

    ``"trusted"`` (the desktop app's advanced-tools switch off) limits the agent to the
    basic five tools, without click's ``button`` and ``double_click``.
    """
    if server_client is None:
        return "trusted"
    try:
        # Only the one label: a session may carry any number of others.
        response = await server_client.get(
            f"/v1/sessions/{quote(session_id, safe='')}/labels",
            params={"key": BROWSER_AGENT_TOOLS_LABEL},
            timeout=_LABEL_LOOKUP_S,
        )
        labels = response.json().get("labels") if response.status_code == 200 else None
    except (httpx.HTTPError, ValueError, AttributeError):
        labels = None
    if not isinstance(labels, dict):
        return "trusted"
    return browser_agent_tools_mode(labels)


def record_host_chrome_answer(
    server_client: httpx.AsyncClient | None, answer: object
) -> bool | None:
    """
    Record the host-Chrome answer the server stamped on a message, as if just read.
    An absent answer (an older server) changes nothing.

    :returns: The answer recorded, or ``None`` when there was none.
    """
    if not isinstance(answer, bool):
        return None
    values = {Feature.CHROME_BROWSER_AGENT_TOOLS.value: answer}
    if answer:
        values[Feature.CHROME_BROWSER.value] = True
    record_server_features(server_client, values)
    return answer


def record_chrome_browser_answer(server_client: httpx.AsyncClient | None, answer: object) -> None:
    """
    Record the ``chrome_browser`` answer the server stamped on a message, as if just read.

    It is the server's own answer, apart from the host-Chrome one, so a flip of
    ``chrome_browser`` alone reaches :func:`mac_chrome_eligible`. An absent answer (an
    older server) changes nothing.
    """
    if isinstance(answer, bool):
        record_server_features(server_client, {Feature.CHROME_BROWSER.value: answer})


async def apply_host_chrome_answer(
    server_client: httpx.AsyncClient | None, answer: object
) -> None:
    """:func:`record_host_chrome_answer`, then stop the tab watches if it says off."""
    if record_host_chrome_answer(server_client, answer) is False:
        await stop_host_chrome_watches()


async def refresh_host_chrome_after_reconnect(server_client: httpx.AsyncClient | None) -> None:
    """
    After the runner reconnects, stop the tab watches if the server turned the feature off.

    Called once per reconnect, after the cached features were invalidated. It does
    nothing (no I/O) while no tab is watched.
    """
    if has_tab_watches() and not await _flags_on(server_client):
        await stop_host_chrome_watches()


async def stop_host_chrome_watches() -> None:
    """
    Host Chrome no longer drives agents here: its tab watches stop too, and so does
    an action still setting up, though no watch exists yet. Without watches this is
    only a counter bump under a lock.
    """
    if has_tab_watches():
        _logger.info("Host Chrome is off for agents; closing its tab watches")
    await close_tab_watches()
