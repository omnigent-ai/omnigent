"""Genie Code CLI's own workspace methods, called through ``genie app-server``.

Genie owns its workspace setup: which Databricks CLI profile serves and bills
its inference (the access workspace), checking that workspace, and signing in.
Omnigent never writes Genie's config; it asks Genie to, through the methods
here. Each use spawns a short-lived ``genie app-server`` on the host's real
``GENIE_HOME``, like the Codex device sign-in in :mod:`harness_login`.

Spawning costs seconds (Genie mints a token and probes its workspace at
startup), so readiness ticks keep reading Genie's config file
(:func:`omnigent.onboarding.harness_install.genie_onboarded`); this module
is for reads and changes a person asked for.

Genie's methods are its ``account/databricks/*`` requests, plus upstream's
``account/login/completed`` and ``account/login/cancel`` for the sign-in.
A Genie without these methods (0.5.1 and older) raises
:class:`GenieMethodsUnsupported`; callers fall back to the terminal steps
("run ``genie``").
"""

from __future__ import annotations

import asyncio
import contextlib
import re
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Any, Literal, cast

from omnigent._platform import resolve_cli_binary
from omnigent.onboarding.harness_login import AppServerError, AppServerSession

# The same override sessions use, so Settings and sessions run the same Genie.
GENIE_PATH_ENV = "OMNIGENT_GENIE_PATH"

# How long a browser sign-in may take; Genie's own sign-in limit is 10 minutes.
SIGN_IN_TIMEOUT_S = 600.0
# The first Genie with the workspace methods; ``genie --version`` answers before any app-server
# starts. A dev build reports 0.0.0, which is not a release, so it is asked rather than refused.
GENIE_WORKSPACE_METHODS_VERSION = (0, 6, 0)
_GENIE_VERSION_TIMEOUT_S = 10.0
_VERSION_PATTERN = re.compile(r"(\d+)\.(\d+)\.(\d+)")
# Genie refuses a browser sign-in with this text when BROWSER=none (on servers, usually).
_BROWSER_SIGN_IN_DISABLED = "BROWSER=none"
# Genie runs the Databricks CLI (20 s bound) for profiles and sign-in checks, and its
# workspace probe takes up to 13 s; choosing a profile does both.
_CHECK_TIMEOUT_S = 30.0
_SELECT_TIMEOUT_S = 60.0
# JSON-RPC "method not found", and serde's "unknown variant" invalid-request answer
# that Codex-based app-servers give for a method name they don't know.
_METHOD_NOT_FOUND = -32601
_INVALID_REQUEST = -32600

StartupStatus = Literal["available", "blocked", "notProbed"]
SelectOutcome = Literal["selected", "signInRequired", "rejected"]
SignInStatus = Literal["completed", "failed", "cancelled", "timedOut", "browserDisabled"]


class GenieMethodsUnsupported(Exception):
    """The installed Genie has no workspace methods; use the terminal steps instead."""


class GenieAppServerError(RuntimeError):
    """Genie refused a request or could not start; the message is Genie's own text."""


@dataclass(frozen=True)
class GenieProfile:
    """A Databricks CLI profile on the host, as Genie lists it."""

    name: str
    host: str
    workspace_id: str | None = None
    # The command that signs in to this profile on the host, for terminal steps.
    login_command: str | None = None


@dataclass(frozen=True)
class GenieProfiles:
    """Every profile Genie could use, and the command that adds one."""

    profiles: tuple[GenieProfile, ...]
    login_command: str | None = None


@dataclass(frozen=True)
class GenieStartupCheck:
    """Whether Genie's access workspace serves Genie Code, from Genie's startup check."""

    status: StartupStatus
    provider_configured: bool
    access_profile: str | None = None
    # Why the check blocked, in Genie's words.
    text: str | None = None
    # Whether Approve for me reviews approvals here; None from a Genie that doesn't say.
    auto_review_available: bool | None = None


@dataclass(frozen=True)
class GenieAccessSelection:
    """How choosing an access profile ended."""

    outcome: SelectOutcome
    # Genie's reason for signInRequired or rejected.
    message: str | None = None


@dataclass(frozen=True)
class GenieSignIn:
    """How a browser sign-in on the host ended."""

    status: SignInStatus
    message: str | None = None
    # The profile signed in to: the name the sign-in was started with.
    profile: str | None = None


class GenieAppServer:
    """One short-lived ``genie app-server`` for workspace reads and changes.

    Use :meth:`open`::

        async with GenieAppServer.open() as genie:
            profiles = await genie.list_profiles()
    """

    def __init__(self, session: AppServerSession) -> None:
        self._session = session
        # The browser sign-in this app-server is running, so a cancel reaches it.
        self._login_id: str | None = None
        # A cancel that came before Genie answered the sign-in's id; it is sent as soon as it does.
        self._cancel_requested = False

    @classmethod
    @contextlib.asynccontextmanager
    async def open(cls, binary: str | None = None) -> AsyncIterator[GenieAppServer]:
        """Start and initialize ``genie app-server``, and stop it on exit.

        :param binary: The Genie executable; tests pass a fake.
        :raises GenieAppServerError: When Genie exits before answering, with the
            last line it printed (e.g. its startup check's block).
        """
        resolved = binary or find_genie_cli()
        if resolved is None:
            raise GenieAppServerError("genie is not installed")
        session = AppServerSession(resolved)
        try:
            try:
                await session.start_app_server()
            except AppServerError as exc:
                # Genie answered `initialize` with an error.
                raise GenieAppServerError(exc.detail or "Genie refused to start.") from exc
            except (ConnectionError, TimeoutError, RuntimeError, OSError) as exc:
                # Genie exited or hung, or couldn't be run at all (not executable, gone).
                raise GenieAppServerError(
                    _last_line(await session.stderr_text()) or "Genie did not start."
                ) from exc
            yield cls(session)
        finally:
            await session.close()

    async def list_profiles(self) -> GenieProfiles:
        """Return the Databricks CLI profiles on the host that Genie could use."""
        result = await self._call("account/databricks/discover", {}, timeout_s=_CHECK_TIMEOUT_S)
        raw_profiles = result.get("profiles")
        profiles = tuple(
            GenieProfile(
                name=item["name"],
                host=item["host"],
                workspace_id=_text(item.get("workspaceId")),
                login_command=_text(item.get("loginCommand")),
            )
            for item in (raw_profiles if isinstance(raw_profiles, list) else [])
            if isinstance(item, dict) and _text(item.get("name")) and _text(item.get("host"))
        )
        return GenieProfiles(profiles, _text(result.get("loginCommand")))

    async def startup_check(self) -> GenieStartupCheck:
        """Run Genie's startup check against its current access workspace."""
        result = await self._call(
            "account/databricks/runStartupCheck", {}, timeout_s=_CHECK_TIMEOUT_S
        )
        status = result.get("status")
        if status not in ("available", "blocked", "notProbed"):
            raise GenieAppServerError(f"Genie's startup check answered {status!r}.")
        return GenieStartupCheck(
            status=cast(StartupStatus, status),
            provider_configured=result.get("providerConfigured") is True,
            access_profile=_text(result.get("accessProfile")),
            text=_text(result.get("text")),
            auto_review_available=(
                result["autoReviewAvailable"]
                if isinstance(result.get("autoReviewAvailable"), bool)
                else None
            ),
        )

    async def select_access_profile(self, profile: str) -> GenieAccessSelection:
        """Ask Genie to use *profile* for Genie Code access; new sessions pick it up.

        :param profile: A Databricks CLI profile name from :meth:`list_profiles`.
        """
        result = await self._call(
            "account/databricks/setup", {"profile": profile}, timeout_s=_SELECT_TIMEOUT_S
        )
        outcome = result.get("outcome")
        if outcome not in ("selected", "signInRequired", "rejected"):
            raise GenieAppServerError(f"Genie answered {outcome!r} to choosing a workspace.")
        return GenieAccessSelection(cast(SelectOutcome, outcome), _text(result.get("message")))

    async def sign_in(
        self,
        profile: str,
        *,
        host: str | None = None,
        timeout_s: float = SIGN_IN_TIMEOUT_S,
    ) -> GenieSignIn:
        """Run the browser sign-in on the host and wait for it to end.

        Give *profile* to sign in to one of the host's profiles. With *host* (a
        workspace URL), the sign-in adds *profile* as a new profile for that
        workspace, which must not exist on the host yet. The browser opens on the
        host machine and its redirect goes to localhost there, so this only
        completes for someone at that machine.

        :param timeout_s: How long to wait before cancelling the sign-in.
        """
        params: dict[str, object] = {"profile": profile}
        if host is not None:
            params["host"] = host
        try:
            started = await self._call("account/databricks/login/start", params)
        except GenieAppServerError as exc:
            if _BROWSER_SIGN_IN_DISABLED in str(exc):
                return GenieSignIn("browserDisabled", str(exc), profile)
            raise
        login_id = _text(started.get("loginId"))
        if login_id is None:
            raise GenieAppServerError("Genie started a sign-in without an id.")
        self._login_id = login_id
        if self._cancel_requested:
            await self._call("account/login/cancel", {"loginId": login_id})
        try:
            success, error = await asyncio.wait_for(
                self._session.wait_completed(login_id), timeout=timeout_s
            )
        except TimeoutError:
            with contextlib.suppress(Exception):
                await self.cancel_sign_in()
            return GenieSignIn("timedOut", "The sign-in did not finish in time.", profile)
        finally:
            self._login_id = None
        if success:
            return GenieSignIn("completed", None, profile)
        if self._cancel_requested:
            # Genie reports a cancelled login as a failure ("Login was not completed").
            return GenieSignIn("cancelled", error, profile)
        return GenieSignIn("failed", error, profile)

    async def cancel_sign_in(self) -> None:
        """Stop the :meth:`sign_in`, now or as soon as Genie has answered its id; it then ends."""
        self._cancel_requested = True
        if self._login_id is not None:
            await self._call("account/login/cancel", {"loginId": self._login_id})

    async def _call(
        self, method: str, params: dict[str, object] | None = None, *, timeout_s: float = 10.0
    ) -> dict[str, Any]:
        """Send one Genie method and return its result.

        :raises GenieMethodsUnsupported: When this Genie doesn't know the method.
        :raises GenieAppServerError: When Genie answers with an error.
        """
        try:
            return await self._session.request(method, params or {}, timeout_s=timeout_s)
        except AppServerError as exc:
            if _is_unsupported(exc):
                raise GenieMethodsUnsupported(method) from exc
            raise GenieAppServerError(exc.detail or f"Genie refused {method}.") from exc
        except ConnectionError as exc:
            raise GenieAppServerError(
                _last_line(await self._session.stderr_text()) or "Genie stopped."
            ) from exc
        except TimeoutError as exc:
            raise GenieAppServerError(f"Genie did not answer {method} in time.") from exc


def find_genie_cli() -> str | None:
    """Resolve the ``genie`` binary: the override, then PATH, then the install dirs."""
    return resolve_cli_binary("genie", env_var=GENIE_PATH_ENV)


async def genie_cli_version(binary: str | None = None) -> str | None:
    """Return the version Genie reports with ``--version``, or None when it can't say.

    :param binary: The Genie executable; None resolves it as sessions do.
    """
    binary = binary or find_genie_cli() or "genie"
    try:
        process = await asyncio.create_subprocess_exec(
            binary,
            "--version",
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
    except OSError:
        return None
    try:
        stdout, _ = await asyncio.wait_for(process.communicate(), timeout=_GENIE_VERSION_TIMEOUT_S)
    except TimeoutError:
        process.kill()
        await process.wait()
        return None
    match = _VERSION_PATTERN.search(stdout.decode(errors="replace"))
    return match.group(0) if match else None


def genie_version_predates_workspace_methods(version: str | None) -> bool:
    """Return whether *version* is a release older than the workspace methods (0.6.0).

    A missing version or a dev build (0.0.0) is not a release, so it is not refused here:
    the Genie is asked, and a Genie without the methods answers method-not-found.
    """
    match = _VERSION_PATTERN.search(version or "")
    if match is None:
        return False
    parsed = (int(match.group(1)), int(match.group(2)), int(match.group(3)))
    if parsed == (0, 0, 0):
        return False
    return parsed < GENIE_WORKSPACE_METHODS_VERSION


def _is_unsupported(error: AppServerError) -> bool:
    """Return whether *error* means "this Genie has no such method"."""
    if error.code == _METHOD_NOT_FOUND:
        return True
    return error.code == _INVALID_REQUEST and "unknown variant" in (error.detail or "")


def _text(value: object) -> str | None:
    """Return *value* when it is a non-empty string, else ``None``."""
    return value if isinstance(value, str) and value else None


def _last_line(text: str) -> str | None:
    """Return the last non-blank line of *text*, e.g. the error Genie exited with."""
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    return lines[-1] if lines else None
