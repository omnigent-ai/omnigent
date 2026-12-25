"""Sign Genie Code CLI in from ``omnigent setup``, through Genie's own requests.

Genie 0.6.0 and later list the Databricks CLI profiles they can use, sign in
with the Databricks CLI they bundle, and record the profile to use, all over
``genie app-server`` (:mod:`omnigent.onboarding.genie_app_server`). So setup can
create a profile on a machine without a Databricks CLI, and sign Genie in
without opening Genie's own screen. Each helper here runs one step on a
short-lived app-server, for the terminal menus in :mod:`omnigent.cli_config`.
Omnigent still writes nothing of Genie's: Genie's requests do.
"""

from __future__ import annotations

import asyncio
import contextlib
import re
import shlex
from collections.abc import Awaitable, Callable, Iterable, Mapping
from typing import TypeVar
from urllib.parse import urlparse

from omnigent.diagnostics import redact_url
from omnigent.onboarding.databricks_config import normalize_workspace_url
from omnigent.onboarding.genie_app_server import (
    GenieAccessSelection,
    GenieAppServer,
    GenieAppServerError,
    GenieProfile,
    GenieProfiles,
    GenieSignIn,
    GenieStartupCheck,
    genie_version_predates_workspace_methods,
)

_Result = TypeVar("_Result")
# How long a cancelled sign-in may take to end once Genie has its cancel.
_CANCEL_GRACE_S = 10.0
# Characters Genie refuses in a profile name.
_PROFILE_NAME_UNSAFE = re.compile(r"[^A-Za-z0-9._@-]")


def _run(step: Callable[[GenieAppServer], Awaitable[_Result]]) -> _Result:
    """Run *step* on a fresh ``genie app-server`` and stop it afterwards."""

    async def _main() -> _Result:
        async with GenieAppServer.open() as genie:
            return await step(genie)

    return asyncio.run(_main())


def installed_genie_predates_setup_requests() -> tuple[bool, str | None]:
    """Return whether the installed Genie is a release without these requests, and its version.

    :returns: ``(True, "0.5.1")`` for a release before 0.6.0. A dev build or a
        Genie that doesn't say its version is not refused here: it is asked, and
        one without the requests answers that it doesn't know them.
    """
    from omnigent.onboarding.harness_install import GENIE_KEY, harness_cli_version

    version, _supported = harness_cli_version(GENIE_KEY)
    return genie_version_predates_workspace_methods(version), version


def list_genie_profiles() -> GenieProfiles:
    """Return the Databricks CLI profiles Genie can use, and its command that adds one.

    :raises GenieMethodsUnsupported: When this Genie has no such request.
    :raises GenieAppServerError: When Genie refuses or doesn't start.
    """
    return _run(lambda genie: genie.list_profiles())


def sign_in_genie(profile: str, *, host: str | None = None) -> GenieSignIn:
    """Run Genie's browser sign-in for *profile* and wait for it to end.

    With *host*, the sign-in creates *profile* for that workspace. Ctrl-C
    cancels the sign-in and returns a ``cancelled`` result instead of raising.

    :param profile: The profile to sign in to, or to create with *host*.
    :param host: The workspace URL of a new profile, e.g.
        ``"https://workspace.example.com"``.
    :raises GenieAppServerError: When Genie refuses or doesn't start.
    """
    return _run(lambda genie: sign_in_until_cancelled(genie, profile, host))


async def sign_in_until_cancelled(
    genie: GenieAppServer, profile: str, host: str | None
) -> GenieSignIn:
    """Run :meth:`GenieAppServer.sign_in`; cancelling this (Ctrl-C) cancels Genie's sign-in.

    :returns: Genie's result, or ``cancelled`` when this task was cancelled
        before the sign-in completed.
    """
    attempt = asyncio.ensure_future(genie.sign_in(profile, host=host))
    try:
        return await asyncio.shield(attempt)
    except asyncio.CancelledError:
        # Ctrl-C cancels asyncio.run's task. Genie may not have answered login/start
        # yet, so give the sign-in a moment to see the cancel and end.
        with contextlib.suppress(Exception):
            await genie.cancel_sign_in()
        try:
            ended = await asyncio.wait_for(asyncio.shield(attempt), timeout=_CANCEL_GRACE_S)
        except (asyncio.CancelledError, Exception):
            attempt.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await attempt
            return GenieSignIn("cancelled", None, profile)
        # A sign-in that finished before Genie saw the cancel did create the profile.
        return ended if ended.status == "completed" else GenieSignIn("cancelled", None, profile)


def use_genie_profile(profile: str) -> tuple[GenieAccessSelection, GenieStartupCheck | None]:
    """Ask Genie to use *profile* for Genie Code, then run its startup check.

    :returns: How choosing the profile ended, and the startup check when Genie
        took the profile and the check answered (``None`` otherwise).
    :raises GenieAppServerError: When Genie refuses or doesn't start.
    """

    async def _step(
        genie: GenieAppServer,
    ) -> tuple[GenieAccessSelection, GenieStartupCheck | None]:
        selection = await genie.select_access_profile(profile)
        if selection.outcome != "selected":
            return selection, None
        try:
            return selection, await genie.startup_check()
        except GenieAppServerError:
            # Genie already took the profile; a check that fails says nothing new about that.
            return selection, None

    return _run(_step)


def workspace_url_from_input(entered: str) -> str | None:
    """Return the workspace URL a person typed, as ``scheme://host``, or ``None``.

    :param entered: E.g. ``"my-ws.example.com/browse?o=1"``; a missing scheme
        means ``https``.
    :returns: E.g. ``"https://my-ws.example.com"``, without any ``user:password@``;
        ``None`` when it names no host.
    """
    with_scheme = entered if entered.startswith(("http://", "https://")) else f"https://{entered}"
    try:
        normalized = redact_url(normalize_workspace_url(with_scheme)) or ""
        hostname = urlparse(normalized).hostname
    except ValueError:
        return None
    if not hostname or any(character.isspace() for character in normalized):
        return None
    return normalized.lower()


def same_workspace(first: str, second: str) -> bool:
    """Return whether two workspace URLs name the same workspace host."""
    return _host_key(first) == _host_key(second)


def _host_key(url: str) -> str:
    # A profile's host comes from ~/.databrickscfg, which may hold one urlparse rejects.
    return workspace_url_from_input(url) or url.lower()


def profile_for_workspace(workspace_url: str, profiles: Iterable[GenieProfile]) -> str | None:
    """Return the first listed profile for *workspace_url*'s host, or ``None``."""
    return next(
        (profile.name for profile in profiles if same_workspace(profile.host, workspace_url)),
        None,
    )


def new_profile_name(workspace_url: str, taken: Iterable[str]) -> str:
    """Name a new profile for *workspace_url* that no listed profile has.

    Uses the name ``omnigent setup`` gives Databricks workspaces everywhere
    (e.g. ``my-ws`` for ``https://my-ws.example.com``), with a number
    when a listed profile or a ``~/.databrickscfg`` section already has it,
    because Genie's sign-in creates the profile only when the name is free.
    """
    from omnigent.onboarding.databricks_config import list_databricks_profiles
    from omnigent.onboarding.setup import _derive_workspace_profile_name

    derived = _derive_workspace_profile_name(normalize_workspace_url(workspace_url), {})
    # Genie takes letters, digits, ".", "_", "@" and "-", and no leading "-"; a host
    # such as "localhost:8080" has no DNS label to name it by.
    base = _PROFILE_NAME_UNSAFE.sub("-", derived).lstrip("-") or "databricks"
    # Genie lists only workspace profiles it can use; account-level or host-less
    # sections in ~/.databrickscfg still hold their names.
    names = {name.lower() for name in [*taken, *list_databricks_profiles()]}
    candidate = base
    number = 2
    while candidate.lower() in names:
        candidate = f"{base}-{number}"
        number += 1
    return candidate


def order_profiles(
    profiles: Iterable[GenieProfile], users: Mapping[str, list[str]]
) -> list[GenieProfile]:
    """Put the profiles Omnigent's other harnesses already use first, keeping Genie's order."""
    listed = list(profiles)
    return [profile for profile in listed if profile.name in users] + [
        profile for profile in listed if profile.name not in users
    ]


def profile_label(profile: GenieProfile, users: Mapping[str, list[str]]) -> str:
    """Return a picker row for *profile*, e.g. ``"my-ws.example.com · profile my-ws"``.

    :param users: Harness names per profile, from :func:`databricks_profile_users`.
    """
    # Never show a "user:password@" from ~/.databrickscfg. redact_url also takes malformed hosts.
    shown = redact_url(profile.host) or profile.host
    host = shown.split("://", 1)[-1].rstrip("/")
    label = f"{host} · profile {profile.name}"
    if harnesses := users.get(profile.name):
        label += f" · used by {', '.join(harnesses)}"
    return label


def databricks_profile_users(config: dict[str, object]) -> dict[str, list[str]]:
    """Return which harnesses route through a Databricks provider, per profile.

    :param config: The global Omnigent config.
    :returns: E.g. ``{"my-ws": ["Claude", "Codex"]}``; empty when no harness
        defaults to a Databricks provider or the providers can't be read.
    """
    from omnigent.errors import OmnigentError
    from omnigent.onboarding.configure_models import family_label
    from omnigent.onboarding.provider_config import (
        ANTHROPIC_FAMILY,
        DATABRICKS_KIND,
        OPENAI_FAMILY,
        PI_SURFACE,
        surface_default_provider,
    )

    users: dict[str, list[str]] = {}
    for surface in (ANTHROPIC_FAMILY, OPENAI_FAMILY, PI_SURFACE):
        try:
            entry = surface_default_provider(config, surface)
        except OmnigentError:
            return {}
        if entry is not None and entry.kind == DATABRICKS_KIND and entry.profile:
            users.setdefault(entry.profile, []).append(family_label(surface))
    return users


def manual_sign_in_command(login_command: str, profile: str, host: str | None) -> str:
    """Return the terminal command that does what Genie's browser sign-in would.

    :param login_command: Genie's command that adds a profile, already quoted
        for the shell, e.g. ``"/home/me/.genie/.../databricks auth login"``.
    """
    arguments = ["--profile", profile]
    if host is not None:
        arguments = ["--host", host, *arguments]
    return f"{login_command} {shlex.join(arguments)}"
