"""Import-safe install metadata types for harness plugins."""

from __future__ import annotations

from dataclasses import dataclass

NPM_REGISTRY = "npm"
"""Latest-version source kind: npm registry ``latest`` dist-tag."""
PYPI_PROJECT = "pypi"
"""Latest-version source kind: PyPI project JSON ``info.version``."""
GITHUB_RELEASE = "github-release"
"""Latest-version source kind: GitHub ``releases/latest`` tag, e.g. ``owner/repo``."""


@dataclass(frozen=True)
class LatestVersionSource:
    """Where a harness's newest published version is read from.

    :param kind: One of :data:`NPM_REGISTRY`, :data:`PYPI_PROJECT`, or
        :data:`GITHUB_RELEASE`.
    :param name: The registry name, e.g. ``"@openai/codex"``, ``"omnigent-kimi"``,
        or ``"owner/repo"``.
    """

    kind: str
    name: str


@dataclass(frozen=True)
class HarnessVersionSource:
    """Version reporting for a harness with no CLI install spec.

    Covers SDK harnesses and pip extras, whose installed version is a Python
    distribution rather than a binary. They report versions but expose no
    update action, because updating them is not an installer run.

    :param display: Human label, e.g. ``"Kimi"``.
    :param distribution: Installed distribution name read with
        :mod:`importlib.metadata`, e.g. ``"omnigent-kimi"``.
    :param latest: Where the newest version comes from; ``None`` reports
        the installed version only.
    """

    display: str
    distribution: str | None = None
    latest: LatestVersionSource | None = None


@dataclass(frozen=True)
class HarnessInstallSpec:
    """Install + auth metadata for one coding-harness CLI.

    This type intentionally lives outside :mod:`omnigent.onboarding` so
    optional harness plugins can declare setup metadata during entry-point
    discovery without importing the onboarding/provider stack.
    """

    display: str
    binary: str
    package: str | None
    login_args: tuple[str, ...] | None = None
    logout_args: tuple[str, ...] | None = None
    status_args: tuple[str, ...] | None = None
    install_hint: str | None = None
    login_status_key: str | None = None
    auth_hint: str | None = None
    install_command: tuple[str, ...] | None = None
    min_version: str | None = None
    """Minimum supported CLI version (inclusive)."""
    max_version_exclusive: str | None = None
    """Maximum supported CLI version (exclusive)."""
    latest_version: LatestVersionSource | None = None
    """Explicit latest-version source; ``None`` derives one from an unpinned npm ``package``."""
    ui_updatable: bool = False
    """Whether the web UI may upgrade this CLI by re-running its installer."""

    def latest_source(self) -> LatestVersionSource | None:
        """Return where this CLI's newest version is published, or ``None``.

        An explicit :attr:`latest_version` wins. Otherwise an unpinned npm
        ``package`` maps to the npm registry. A version-pinned package
        (``pkg@1.2.3``) has no source: an update would reinstall the pin, so
        "newer than installed" can never be satisfied.

        :returns: The :class:`LatestVersionSource`, e.g.
            ``LatestVersionSource("npm", "@openai/codex")``, or ``None``.
        """
        if self.latest_version is not None:
            return self.latest_version
        if self.package is None:
            return None
        if self.package.rfind("@") > 0:
            return None
        return LatestVersionSource(NPM_REGISTRY, self.package)


@dataclass(frozen=True)
class SetupStep:
    """One requirement in getting a harness ready to run on a host.

    Serialized into the ``GET /v1/harnesses`` catalog (``setup_steps``) so the
    web UI can render a "set up this agent" checklist that mirrors what
    ``omnigent setup`` walks a user through — one row per requirement, in order.

    :param kind: Machine id for the requirement, ``"install"`` or ``"auth"``.
    :param title: Human row label (e.g. ``"Install Codex"``,
        ``"Set up authentication"``).
    :param detail: Optional one-line explanation of what the step means for
        this harness (e.g. "Sign in with your subscription, an API key, or a
        gateway").
    :param action: How the user resolves it — ``"install"`` (a one-click
        install the server performs), ``"auth"`` (the UI opens an inline
        credential form; the harness's subscription login, if any, is one option
        inside it via :attr:`command`), ``"command"`` (a command the user runs
        on the host, in :attr:`command`), or ``"setup"`` (run ``omni setup`` —
        the fallback for auth methods the UI can't drive).
    :param command: The command for ``action="command"``/``"setup"`` steps
        (e.g. ``"codex login"``); ``None`` for one-click installs.
    :param status_key: Which readiness sub-state marks this step done, or
        ``None`` when the host can't determine it (the step renders as an
        informational instruction, not a tracked ✓/○). ``"installed"`` →
        done once the binary is present; ``"authed"`` → done once the harness
        reports it's authenticated.
    """

    kind: str
    title: str
    detail: str
    action: str
    command: str | None = None
    status_key: str | None = None

    def as_dict(self) -> dict[str, str | None]:
        """JSON-serializable row for the ``/v1/harnesses`` catalog."""
        return {
            "kind": self.kind,
            "title": self.title,
            "detail": self.detail,
            "action": self.action,
            "command": self.command,
            "status_key": self.status_key,
        }
