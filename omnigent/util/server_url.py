"""The one representation of an Omnigent server URL.

An Omnigent server is addressed by two related but distinct URLs:

- the **API base** — what requests are sent to. For a Databricks
  workspace-hosted deployment this is the API proxy mount
  (``https://<ws>/api/2.0/omnigent``), an implementation detail.
- the **display URL** — what the user recognizes and what messages,
  login hints, and browser opens should show. For workspace-hosted
  deployments this is the workspace SPA mount (``https://<ws>/omnigent``),
  carrying the ``?o=<org>`` workspace selector when one is known so a
  copy-pasted URL still routes to the right workspace on a
  multi-workspace account host.

:class:`ServerUrl` binds the two together with the org id, so callers
never rebuild either form ad hoc: wire traffic uses
:attr:`ServerUrl.api_base`, anything user-facing uses
:attr:`ServerUrl.display`.
"""

from __future__ import annotations

import re
import urllib.parse
from dataclasses import dataclass

# A host-sharded Databricks deployment mounts the API at this path; an
# unsharded / single-replica server mounts elsewhere (usually the root).
# This is the routing-relevant shape of a server URL (see
# ``omnigent.cli_auth.databricks_request_headers``, which keys off it).
WORKSPACE_API_PATH = "/api/2.0/omnigent"

# The workspace SPA mount the web UI lives on — the URL shape users
# recognize for a workspace-hosted deployment.
WORKSPACE_UI_PATH = "/omnigent"


def format_host_port(host: str, port: int) -> str:
    """Format a URL authority or TCP endpoint, bracketing IPv6 literals.

    :param host: DNS name, IPv4 address, or bare or bracketed IPv6 address.
    :param port: TCP port number.
    :returns: An authority such as ``"[::1]:6767"``.
    """
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    return f"{host}:{port}"


def is_workspace_hosted_url(base_url: str) -> bool:
    """Whether *base_url* is a host-sharded deployment mount.

    True for the host-sharded mount (``https://<host>/api/2.0/omnigent``), which
    is the only deployment fronted by the sharding layer. Used to gate behavior
    that only applies there (see
    :func:`omnigent.cli_auth.databricks_request_headers`).

    :param base_url: Omnigent server base URL, e.g.
        ``"https://example.databricks.com/api/2.0/omnigent"``.
    :returns: ``True`` when the URL path is the workspace API mount.
    """
    return urllib.parse.urlsplit(base_url.rstrip("/")).path == WORKSPACE_API_PATH


def org_id_from_url(url: str) -> str | None:
    """Extract the ``?o=<workspace-id>`` workspace selector from *url*.

    A Databricks host can front many workspaces under one hostname, where
    the bare host resolves to the account and ``?o=<workspace-id>`` picks
    the workspace. The selector is threaded into both the login (to bind
    the grant to the workspace) and every API request (to route to it).

    :param url: A user-supplied server URL, possibly carrying ``?o=``,
        e.g. ``"https://acme.databricks.com/?o=123"``.
    :returns: The workspace id, e.g. ``"123"``, or ``None`` when absent.
    """
    values = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query).get("o")
    return values[0] if values and values[0] else None


@dataclass(frozen=True)
class ServerUrl:
    """An Omnigent server URL: canonical API base plus workspace selector.

    Construct via :meth:`from_api_base` (which resolves the org id from
    the URL itself or the stored login record), or directly when the org
    id is already in hand (e.g. parsed from raw ``--server`` input).
    """

    api_base: str
    """Canonical API base without trailing slash, query, or fragment,
    e.g. ``"https://ws.databricks.com/api/2.0/omnigent"`` or
    ``"http://127.0.0.1:6767"``. Every request targets this."""

    org_id: str | None = None
    """The ``?o=`` workspace selector when known, e.g. ``"123"``. Routes
    requests and browser links on multi-workspace account hosts."""

    def __post_init__(self) -> None:
        # Enforce the documented ``api_base`` invariant (no trailing slash,
        # query, or fragment) on every construction path: callers append
        # request paths to it, so a stray ``?o=`` would corrupt them
        # (``…?o=123/v1/me``). A ``?o=`` selector on the URL becomes the org
        # id when none was given explicitly.
        stripped = self.api_base.rstrip("/")
        parsed = urllib.parse.urlsplit(stripped)
        if parsed.query or parsed.fragment:
            if self.org_id is None:
                object.__setattr__(self, "org_id", org_id_from_url(stripped))
            stripped = urllib.parse.urlunsplit(
                (parsed.scheme, parsed.netloc, parsed.path, "", "")
            ).rstrip("/")
        object.__setattr__(self, "api_base", stripped)

    @classmethod
    def from_api_base(cls, api_base: str) -> ServerUrl:
        """Build a :class:`ServerUrl` from an API base string.

        The org id is taken from the URL's own ``?o=`` query when present
        (and the query is stripped off the stored base), else from the
        ``omnigent login`` record for the base, else left unset.

        :param api_base: The API base URL, possibly carrying ``?o=``, e.g.
            ``"https://ws.databricks.com/api/2.0/omnigent?o=123"``.
        :returns: The parsed :class:`ServerUrl`.
        """
        # ``__post_init__`` strips the query/fragment and absorbs a ``?o=``
        # selector into ``org_id``; only the stored-record fallback lives here.
        resolved = cls(api_base=api_base)
        if resolved.org_id is not None:
            return resolved
        # Deferred: cli_auth imports this module's constants at load time.
        from omnigent.cli_auth import load_databricks_org_id

        return cls(
            api_base=resolved.api_base,
            org_id=load_databricks_org_id(resolved.api_base),
        )

    @property
    def is_workspace_hosted(self) -> bool:
        """Whether this server is a Databricks workspace-hosted mount."""
        return is_workspace_hosted_url(self.api_base)

    @property
    def workspace_host(self) -> str | None:
        """The fronting workspace origin for a workspace-hosted server.

        :returns: e.g. ``"https://ws.databricks.com"``, or ``None`` when
            this server is not workspace-hosted.
        """
        if not self.is_workspace_hosted:
            return None
        parsed = urllib.parse.urlsplit(self.api_base)
        return f"{parsed.scheme}://{parsed.netloc}"

    @property
    def display(self) -> str:
        """The user-facing form of this server URL.

        Workspace-hosted servers show the SPA mount the user recognizes
        (``https://<ws>/omnigent``) instead of the internal API proxy
        path, with ``?o=<org>`` appended when the selector is known — so
        the URL both reads right and, when copy-pasted (into a browser or
        ``omnigent login``), still routes to the right workspace. Every
        other URL is shown as-is.

        :returns: e.g. ``"https://ws.databricks.com/omnigent?o=123"`` or
            ``"http://127.0.0.1:6767"``.
        """
        if not self.is_workspace_hosted:
            return self.api_base
        parsed = urllib.parse.urlsplit(self.api_base)
        query = urllib.parse.urlencode({"o": self.org_id}) if self.org_id else ""
        return urllib.parse.urlunsplit(
            (parsed.scheme, parsed.netloc, WORKSPACE_UI_PATH, query, "")
        )


def display_server_url(base_url: str) -> str:
    """Map an Omnigent server base URL to the user-facing form to show.

    Convenience wrapper over :attr:`ServerUrl.display` for call sites that
    hold a plain API-base string: the org id is resolved from the URL's
    own ``?o=`` query or the stored ``omnigent login`` record (see
    :meth:`ServerUrl.from_api_base`).

    :param base_url: Omnigent server base URL, e.g.
        ``"https://example.databricks.com/api/2.0/omnigent"`` or
        ``"http://127.0.0.1:6767"``.
    :returns: The display URL, e.g.
        ``"https://example.databricks.com/omnigent?o=123"`` or
        ``"http://127.0.0.1:6767"``.
    """
    return ServerUrl.from_api_base(base_url).display


def _is_public_workspace_host(
    hostname: str,
    *,
    suffixes: tuple[str, str, str] = (
        ".cloud.databricks.com",
        ".gcp.databricks.com",
        ".azuredatabricks.net",
    ),
) -> bool:
    """Match standard workspace labels within the three public cloud namespaces."""
    cloud, gcp, azure = (re.escape(suffix) for suffix in suffixes)
    label = r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?"
    return (
        re.fullmatch(
            rf"(?:{label}(?:{cloud}|{gcp})|adb-[0-9]+(?:\.[0-9]+)?{azure})",
            hostname,
            re.IGNORECASE,
        )
        is not None
    )


def workspace_browser_base(api_base: str, workspace_id: int) -> str | None:
    """Map a bound public workspace API connection to its selected browser base.

    Unlike display URLs for arbitrary servers, shared links must not expose a
    private connection address. Only standard public workspace hosts qualify;
    deployment-specific host overrides deliberately do not participate.
    """
    if type(workspace_id) is not int or workspace_id <= 0:
        return None
    if any(ord(char) <= 32 for char in api_base) or "\\" in api_base:
        return None
    try:
        parsed = urllib.parse.urlsplit(api_base)
        if (
            parsed.scheme != "https"
            or parsed.username is not None
            or parsed.password is not None
            or parsed.port is not None
            or parsed.fragment
            or parsed.path not in (WORKSPACE_API_PATH, WORKSPACE_API_PATH + "/")
        ):
            return None
        if not _is_public_workspace_host(parsed.netloc):
            return None
        if parsed.query and urllib.parse.parse_qsl(parsed.query, keep_blank_values=True) != [
            ("o", str(workspace_id))
        ]:
            return None
    except ValueError:
        return None
    return ServerUrl(api_base=api_base, org_id=str(workspace_id)).display
