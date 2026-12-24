"""Finds MCP credentials an operator wrote literally into an agent spec.

An operator-authored server agent's bundle is served as written to every runner that loads it,
which includes the runner of anyone who starts a session on the agent and so owns that session.
A credential written into an MCP server's url, headers, env or args therefore reaches each of
those users. A ``${VAR}`` or ``$VAR`` reference in url, headers or env does not: each runner
expands it from its own environment. Run these checks on a spec parsed with ``expand_env=False``
so that references still read as references.
"""

from __future__ import annotations

import itertools
import logging
import re
from collections.abc import Iterator
from typing import NamedTuple
from urllib.parse import parse_qsl, urlsplit

from omnigent.spec.types import AgentSpec, MCPServerConfig

# Each literal MCP credential in a server agent is logged once per registration under this fixed
# prefix, with names only and never values, so its rate can be counted from the server logs.
LOG_PREFIX = "OMNIGENT_OPERATOR_MCP_LITERAL_CREDENTIAL"

_logger = logging.getLogger(__name__)

# Words that make a header, env, query or flag name a credential name. Names are split into words,
# so ``MAX_TOKENS``, ``TOKENIZERS_PARALLELISM`` and ``X-Author`` are not credential names.
_CREDENTIAL_NAME_WORDS = frozenset(
    {
        "token",
        "secret",
        "password",
        "passwd",
        "pwd",
        "pass",
        "apikey",
        "accesskey",
        "privatekey",
        "credential",
        "credentials",
        "auth",
        "authorization",
        "cookie",
        "signature",
        "bearer",
        "pat",
        # URL signature parameter (``sig=`` in a SAS URL).
        "sig",
        # Joined pairs of key names that carry a key (``SIGNING_KEY``,
        # ``Ocp-Apim-Subscription-Key``, ``x-functions-key``). A bare ``key`` is not a credential
        # word: ``PRIMARY_KEY``, ``CACHE_KEY``
        # and ``S3_KEY`` name ordinary settings.
        "signingkey",
        "subscriptionkey",
        "functionskey",
    }
)
# Suffixes that make one compound word a credential name, such as ``GITHUBTOKEN`` or
# ``PGPASSWORD``.
_CREDENTIAL_NAME_SUFFIXES = (
    "token",
    "secret",
    "password",
    "passwd",
    "apikey",
    "accesskey",
    "privatekey",
    "credential",
)
# A name ending in one of these words names where a credential is, what kind it is or what it is
# for, not the credential itself (``TOKEN_FILE``, ``AUTH_TYPE``, ``AUTH0_DOMAIN``,
# ``TOKEN_AUDIENCE``).
_NON_SECRET_LAST_WORDS = frozenset(
    {
        "file",
        "path",
        "dir",
        "type",
        "mode",
        "id",
        "url",
        "uri",
        "endpoint",
        "host",
        "method",
        "provider",
        "name",
        "audience",
        "issuer",
        "domain",
        "tenant",
        "realm",
        "project",
        "mount",
        "scope",
        "scopes",
        "user",
        "username",
        "client",
        "account",
        "role",
        "server",
        "header",
        "engine",
        "principal",
        "service",
        "group",
        "version",
        "resource",
    }
)
# A leading word that negates or bounds the name (``--no-auth``, ``--max-tokens``).
_NON_SECRET_FIRST_WORDS = frozenset({"no", "max", "min"})
_NAME_WORD = re.compile(r"[A-Z]?[a-z0-9]+|[A-Z]+(?![a-z])")
# A value made only of ``${VAR}`` / ``$VAR`` references, optionally after an auth scheme word.
_REFERENCE = re.compile(r"\$\{[A-Za-z_][A-Za-z0-9_]*\}|\$[A-Za-z_][A-Za-z0-9_]*")
# What a value holds once its references are removed when nothing literal is left: separators,
# empty ``name=`` or ``name:`` labels, and an auth scheme word (``Bearer ``).
_NO_LITERAL = re.compile(r"(?:[A-Za-z]+ )?(?:[\s;,&|]|[A-Za-z0-9_.-]+[=:](?=[\s;,&|]|$))*")
_PATH_VALUE = re.compile(r"(?:/|\./|\.\./|~/)\S*")
# A long run of key characters: a token when it has a digit or both letter cases.
_KEY_LIKE_RUN = re.compile(r"[A-Za-z0-9_\-+/=.]{20,}")
# A dotted host name (``dev-abc123xyz.us.auth0.com``): letters, digits and hyphens per label,
# and an all-letter last label, which a JWT's or key's last segment is not.
_HOST_NAME = re.compile(r"(?:[A-Za-z0-9-]+\.)+[A-Za-z]{2,}")
# ``NAME=value`` positional args (``-e GITHUB_TOKEN=...``, ``PGPASSWORD=...``).
_ASSIGNMENT_ARG = re.compile(r"([A-Za-z_][A-Za-z0-9_.-]*)=(.*)", re.S)
# ``Name: value`` header args (``--header "Authorization: Bearer ..."``).
_HEADER_ARG = re.compile(r"([A-Za-z][A-Za-z0-9-]*):[ \t]*(\S.*)", re.S)
# The end of a PEM private key's first line, alone or inside a service-account JSON.
_PRIVATE_KEY_MARKER = "PRIVATE KEY-----"


class LiteralCredential(NamedTuple):
    """A literal MCP credential: the server, its field, and whether it is unambiguous.

    ``high_confidence`` findings (a URL password, or a credential-named value shaped like a token)
    are the ones the refusal switch acts on; the rest are only logged.
    """

    server: str
    field: str
    high_confidence: bool


def _is_credential_name(name: str) -> bool:
    words = [word.lower() for word in _NAME_WORD.findall(name)]
    if not words or words[-1] in _NON_SECRET_LAST_WORDS or words[0] in _NON_SECRET_FIRST_WORDS:
        return False
    # Adjacent words also count joined, so ``X-Api-Key`` and ``--access-key`` match.
    candidates = [*words, *(first + second for first, second in itertools.pairwise(words))]
    return any(
        word in _CREDENTIAL_NAME_WORDS or word.endswith(_CREDENTIAL_NAME_SUFFIXES)
        for word in candidates
    )


def _literal_part(value: str | None) -> str:
    """The literal text left in *value* once its references are removed, or ``""`` if none."""
    if not value:
        return ""
    if not _REFERENCE.search(value):
        return value
    rest = _REFERENCE.sub("", value)
    return "" if _NO_LITERAL.fullmatch(rest) else rest


def _looks_like_a_token(value: str) -> bool:
    # Checked before the URL rule: a service-account JSON holds ``token_uri`` next to its key.
    if _PRIVATE_KEY_MARKER in value:
        return True
    # A URL's password is checked on its own (``_url_finding``); the rest of a URL, and a host
    # name, name where to authenticate, not a credential.
    if "://" in value:
        return False
    return any(
        any(c.isdigit() for c in run)
        or (any(c.isupper() for c in run) and any(c.islower() for c in run))
        for run in _KEY_LIKE_RUN.findall(value)
        if not _HOST_NAME.fullmatch(run)
    )


def _named_value_finding(name: str, value: str, *, paths: bool = False) -> bool | None:
    """``None`` when *name*=*value* is no credential, else whether it is a high-confidence one.

    *paths* is set for env and args settings, which may give a credential file's path
    (``CLIENT_SECRET=/run/secrets/client``); a header value never does.
    """
    if not _is_credential_name(name):
        return None
    literal = _literal_part(value)
    if not literal or (paths and _PATH_VALUE.fullmatch(literal)):
        return None
    return _looks_like_a_token(literal)


def _url_finding(url: str) -> bool | None:
    try:
        parts = urlsplit(url)
        password = parts.password
    except ValueError:
        return None
    if _literal_part(password):
        return True
    # A token used as the username with no password (``https://<token>@host``). A long ID there has
    # the same shape, so this is only logged, never refused.
    username = _literal_part(parts.username)
    username_hit = (
        False if password is None and username and _looks_like_a_token(username) else None
    )
    # Credential-named parameters count in the fragment too (``#token=...``), which clients that
    # pass tokens to browser-style endpoints use. A secret embedded as a bare path segment has no
    # name to match and is not detected.
    found = [
        _named_value_finding(name, value)
        for component in (parts.query, parts.fragment)
        for name, value in parse_qsl(component, keep_blank_values=False)
    ]
    return _strongest([*found, username_hit])


def _strongest(found: list[bool | None]) -> bool | None:
    hits = [hit for hit in found if hit is not None]
    return any(hits) if hits else None


def _url_arg_finding(value: str) -> bool | None:
    # A DSN or URL value with a userinfo password carries its credential whatever its name
    # (``DATABASE_URL``), so it is checked like the url field. A hostless DSN
    # (``postgresql:///db?host=/sock&password=...``) still has a scheme.
    if "://" not in value:
        return None
    try:
        has_scheme = bool(urlsplit(value).scheme)
    except ValueError:
        return None
    return _url_finding(value) if has_scheme else None


def _value_finding(name: str, value: str, *, paths: bool = False) -> bool | None:
    return _strongest([_named_value_finding(name, value, paths=paths), _url_arg_finding(value)])


def _positional_finding(arg: str) -> bool | None:
    """A positional arg or a flag's ``=value``: a URL, ``NAME=value`` or ``Name: value``.

    One with spaces that is no header (an ``sh -c`` script, a keyword DSN such as
    ``host=db password=...``) is checked as the args it splits into.
    """
    header = _HEADER_ARG.fullmatch(arg)
    words = arg.split()
    if header is None and len(words) > 1:
        return _args_finding(words)
    found = [_url_arg_finding(arg)]
    assignment = _ASSIGNMENT_ARG.fullmatch(arg)
    if assignment is not None:
        found.append(_value_finding(assignment.group(1), assignment.group(2), paths=True))
    if header is not None:
        found.append(_value_finding(header.group(1), header.group(2)))
    return _strongest(found)


def _args_finding(args: list[str]) -> bool | None:
    found: list[bool | None] = []
    for i, arg in enumerate(args):
        if arg.startswith("-"):
            name, sep, value = arg.lstrip("-").partition("=")
            if sep:
                # ``--env=GITHUB_TOKEN=...`` and ``--header=Authorization: ...`` nest a name.
                found.append(_named_value_finding(name, value, paths=True))
                found.append(_positional_finding(value))
            elif i + 1 < len(args) and not args[i + 1].startswith("-"):
                found.append(_named_value_finding(name, args[i + 1], paths=True))
            continue
        found.append(_positional_finding(arg))
    return _strongest(found)


def _server_findings(server: MCPServerConfig) -> Iterator[tuple[str, bool]]:
    if server.url:
        hit = _url_finding(server.url)
        if hit is not None:
            yield "url", hit
    # Headers never name a file, so only env may give a credential path.
    for field_name, values, paths in (
        ("headers", server.headers, False),
        ("env", server.env, True),
    ):
        # The parser keeps an ``env:`` or ``headers:`` with no entries as ``None``, and with
        # ``expand_env=False`` a value can stay a non-string YAML scalar.
        hit = _strongest(
            [
                _value_finding(str(k), str(v), paths=paths)
                for k, v in (values or {}).items()
                if v is not None
            ]
        )
        if hit is not None:
            yield field_name, hit
    hit = _args_finding(server.args)
    if hit is not None:
        yield "args", hit


def literal_credential_fields(server: MCPServerConfig) -> list[str]:
    """The fields of *server* (``url``, ``headers``, ``env``, ``args``) that hold a literal."""
    return [field_name for field_name, _ in _server_findings(server)]


def _servers(spec: AgentSpec) -> Iterator[MCPServerConfig]:
    """The MCP servers of *spec* and of every sub-agent in its bundle."""
    yield from spec.mcp_servers
    for sub_agent in spec.sub_agents:
        yield from _servers(sub_agent)


def report_literal_credentials(
    raw_spec: AgentSpec, agent_name: str, *, enforced: bool
) -> list[LiteralCredential]:
    """Logs each literal MCP credential in *raw_spec* and its sub-agents, and returns them.

    :param raw_spec: The agent spec parsed with ``expand_env=False``.
    :param agent_name: The agent's name, for the log line.
    :param enforced: Whether the caller refuses the registration on a high-confidence finding,
        for the log line.
    """
    findings = [
        LiteralCredential(server.name, field_name, high)
        for server in _servers(raw_spec)
        for field_name, high in _server_findings(server)
    ]
    for finding in findings:
        _logger.warning(
            "%s agent=%s server=%s field=%s confidence=%s enforced=%s",
            LOG_PREFIX,
            agent_name,
            finding.server,
            finding.field,
            "high" if finding.high_confidence else "low",
            str(enforced).lower(),
        )
    return findings
