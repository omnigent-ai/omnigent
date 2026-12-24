"""Literal MCP credentials in an operator-authored agent are reported at registration."""

import asyncio
import logging
import os
import tempfile
import textwrap
import threading
from collections.abc import Iterator
from pathlib import Path

import pytest
import yaml

from omnigent import cli
from omnigent.server import app
from omnigent.spec import load, materialize_bundle
from omnigent.spec.literal_credentials import (
    LOG_PREFIX,
    literal_credential_fields,
    report_literal_credentials,
)
from omnigent.spec.types import AgentSpec, MCPServerConfig

# Placeholder values; only their shape matters here. _LITERAL is a literal that is not shaped
# like a token (a low-confidence finding); _TOKEN is shaped like one (high confidence).
_LITERAL = "placeholder-value"
_TOKEN = "Abcd1234" * 3
_DSN = f"postgresql://app:{_LITERAL}@db.example.com/x"

_CASES = [
    (MCPServerConfig(name="a", url=f"https://user:{_LITERAL}@mcp.example.com/sse"), ["url"]),
    (MCPServerConfig(name="a", url=f"https://mcp.example.com/sse?api_key={_LITERAL}"), ["url"]),
    (MCPServerConfig(name="a", url="https://mcp.example.com/sse?region=us"), []),
    (MCPServerConfig(name="a", url=f"https://mcp.example.com/sse#token={_LITERAL}"), ["url"]),
    (MCPServerConfig(name="a", url="https://mcp.example.com/sse#token=${MCP_TOKEN}"), []),
    (MCPServerConfig(name="a", url="https://mcp.example.com/sse#section-2"), []),
    (MCPServerConfig(name="a", url="https://mcp.example.com/sse?token=${MCP_TOKEN}"), []),
    (
        MCPServerConfig(
            name="a", url="https://mcp.example.com", headers={"Authorization": _LITERAL}
        ),
        ["headers"],
    ),
    (
        MCPServerConfig(
            name="a",
            url="https://mcp.example.com",
            headers={"Authorization": "Bearer ${MCP_TOKEN}", "Accept": "text/event-stream"},
        ),
        [],
    ),
    (
        MCPServerConfig(name="a", transport="stdio", command="x", env={"GITHUB_TOKEN": _LITERAL}),
        ["env"],
    ),
    (MCPServerConfig(name="a", transport="stdio", command="x", env={"LOG_LEVEL": "debug"}), []),
    (
        MCPServerConfig(name="a", transport="stdio", command="x", args=["--password", _LITERAL]),
        ["args"],
    ),
    (
        MCPServerConfig(name="a", transport="stdio", command="x", args=[f"--api-key={_LITERAL}"]),
        ["args"],
    ),
    (
        MCPServerConfig(
            name="a", transport="stdio", command="x", args=["--token", "${MCP_TOKEN}", "--verbose"]
        ),
        [],
    ),
    (
        MCPServerConfig(
            name="a",
            transport="stdio",
            command="x",
            args=[f"postgresql://app:{_LITERAL}@db.example.com/x"],
        ),
        ["args"],
    ),
    (
        MCPServerConfig(
            name="a",
            transport="stdio",
            command="x",
            args=[f"--dsn=mysql://app:{_LITERAL}@db.example.com"],
        ),
        ["args"],
    ),
    (
        MCPServerConfig(
            name="a",
            transport="stdio",
            command="x",
            args=["postgresql://app:${DB_PASSWORD}@db.example.com/x"],
        ),
        [],
    ),
    (
        MCPServerConfig(
            name="a", transport="stdio", command="x", args=["postgresql://app@db.example.com/x"]
        ),
        [],
    ),
    # A NAME=value positional arg is checked by name like --name=value.
    (
        MCPServerConfig(
            name="a",
            transport="stdio",
            command="docker",
            args=["run", "-e", f"GITHUB_TOKEN={_TOKEN}"],
        ),
        ["args"],
    ),
    (
        MCPServerConfig(name="a", transport="stdio", command="x", args=[f"PGPASSWORD={_LITERAL}"]),
        ["args"],
    ),
    (MCPServerConfig(name="a", transport="stdio", command="x", args=["LOG_LEVEL=debug"]), []),
    # $VAR references are expanded like ${VAR}.
    (
        MCPServerConfig(name="a", transport="stdio", command="x", env={"API_TOKEN": "$API_TOKEN"}),
        [],
    ),
    # A DSN password counts whatever the setting's name.
    (
        MCPServerConfig(name="a", transport="stdio", command="x", env={"DATABASE_URL": _DSN}),
        ["env"],
    ),
    (
        MCPServerConfig(name="a", transport="stdio", command="x", args=[f"DATABASE_URL={_DSN}"]),
        ["args"],
    ),
    (
        MCPServerConfig(
            name="a",
            transport="stdio",
            command="x",
            args=[f"postgresql:///db?host=/run/pg&password={_LITERAL}"],
        ),
        ["args"],
    ),
    (
        MCPServerConfig(
            name="a",
            transport="stdio",
            command="x",
            args=[f"host=db user=app password={_LITERAL}"],
        ),
        ["args"],
    ),
    # Names nested in a flag's value, header args and shell scripts.
    (
        MCPServerConfig(
            name="a", transport="stdio", command="docker", args=[f"--env=GITHUB_TOKEN={_TOKEN}"]
        ),
        ["args"],
    ),
    (
        MCPServerConfig(
            name="a",
            transport="stdio",
            command="x",
            args=["--header", f"Authorization: Bearer {_TOKEN}"],
        ),
        ["args"],
    ),
    (
        MCPServerConfig(
            name="a",
            transport="stdio",
            command="sh",
            args=["-c", f"export GITHUB_TOKEN={_TOKEN}; exec server -v"],
        ),
        ["args"],
    ),
    (MCPServerConfig(name="a", url=f"https://{_TOKEN}@mcp.example.com/sse"), ["url"]),
    # A literal next to a reference is found, and a value of references only is not.
    (
        MCPServerConfig(
            name="a",
            url="https://mcp.example.com",
            headers={"Cookie": f"session={_TOKEN}; tenant=${{TENANT}}"},
        ),
        ["headers"],
    ),
    (
        MCPServerConfig(
            name="a",
            url="https://mcp.example.com",
            headers={"Cookie": "session=${SESSION}; tenant=${TENANT}"},
        ),
        [],
    ),
    # A token-shaped header is found even when it starts with a slash.
    (
        MCPServerConfig(
            name="a", url="https://mcp.example.com", headers={"X-Api-Key": f"/{_TOKEN}"}
        ),
        ["headers"],
    ),
    # A reference used as the URL username is not a token.
    (
        MCPServerConfig(
            name="a", url="https://${MCP_ACCOUNT_V2_PRODUCTION_SERVICE}@mcp.example.com/sse"
        ),
        [],
    ),
    (
        MCPServerConfig(name="a", url=f"https://mcp.example.com/sse?sv=2024&sig={_LITERAL}"),
        ["url"],
    ),
    (
        MCPServerConfig(name="a", transport="stdio", command="x", env={"SIGNING_KEY": _LITERAL}),
        ["env"],
    ),
    (
        MCPServerConfig(
            name="a",
            url="https://mcp.example.com",
            headers={"Ocp-Apim-Subscription-Key": _LITERAL, "x-functions-key": _LITERAL},
        ),
        ["headers"],
    ),
]

# Ordinary settings whose names only contain a credential word's letters, or that name where a
# credential is kept or what kind it is.
_NON_SECRETS = [
    MCPServerConfig(name="a", transport="stdio", command="x", env={"MAX_TOKENS": "4096"}),
    MCPServerConfig(
        name="a", transport="stdio", command="x", env={"TOKENIZERS_PARALLELISM": "false"}
    ),
    MCPServerConfig(name="a", transport="stdio", command="x", env={"CLOUD_AUTH_TYPE": "pat"}),
    MCPServerConfig(
        name="a",
        transport="stdio",
        command="x",
        env={"GOOGLE_APPLICATION_CREDENTIALS": "/secrets/sa.json"},
    ),
    MCPServerConfig(
        name="a", transport="stdio", command="x", env={"CLIENT_SECRET_PATH": "secrets/c.json"}
    ),
    MCPServerConfig(
        name="a",
        transport="stdio",
        command="x",
        env={"CLIENT_SECRET": "/run/secrets/Client_Secret_v2"},
    ),
    MCPServerConfig(name="a", transport="stdio", command="x", args=["--max-tokens", "4096"]),
    MCPServerConfig(
        name="a", transport="stdio", command="x", args=["--credentials", "/secrets/sa.json"]
    ),
    MCPServerConfig(
        name="a", transport="stdio", command="x", args=["--token-file", "/run/secrets/t"]
    ),
    MCPServerConfig(name="a", transport="stdio", command="x", args=["--no-auth", "server.py"]),
    MCPServerConfig(name="a", url="https://mcp.example.com", headers={"X-Author": "ops"}),
    MCPServerConfig(name="a", transport="stdio", command="x", env={"PRIMARY_KEY": "customer_id"}),
    MCPServerConfig(
        name="a", transport="stdio", command="x", env={"MCP_URL": "https://mcp.example.com/sse"}
    ),
    MCPServerConfig(
        name="a", transport="stdio", command="sh", args=["-c", "exec server --max-tokens 4096"]
    ),
    MCPServerConfig(
        name="a", transport="stdio", command="x", args=["postgresql://app@db.example.com/x"]
    ),
]


# Auth settings that name where or how to authenticate, not a credential.
_AUTH_SETTINGS = [
    MCPServerConfig(
        name="a",
        transport="stdio",
        command="x",
        env={"AUTH0_DOMAIN": "dev-abc123xyz.us.auth0.com"},
    ),
    MCPServerConfig(
        name="a",
        transport="stdio",
        command="x",
        env={"AUTH0_AUDIENCE": "https://api.example.com/v1"},
    ),
    MCPServerConfig(
        name="a",
        transport="stdio",
        command="x",
        env={"AUTH_ISSUER": "https://login.microsoftonline.com/00000000-tenant/v2.0"},
    ),
    MCPServerConfig(
        name="a",
        transport="stdio",
        command="x",
        env={"SECRET_MANAGER_PROJECT": "my-gcp-project-123456"},
    ),
    MCPServerConfig(
        name="a",
        transport="stdio",
        command="x",
        env={"VAULT_SECRET_MOUNT": "kv-team-platform-prod2"},
    ),
    MCPServerConfig(
        name="a",
        transport="stdio",
        command="x",
        args=["--token-audience", "https://api.example.com/v1"],
    ),
    MCPServerConfig(
        name="a",
        url="https://mcp.example.com",
        headers={"X-Auth-Tenant": "contoso-tenant-0000001"},
    ),
]


class _Capture(logging.Handler):
    def __init__(self) -> None:
        super().__init__(level=logging.WARNING)
        self.messages: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.messages.append(record.getMessage())


def _capture() -> _Capture:
    handler = _Capture()
    logging.getLogger("omnigent.spec.literal_credentials").addHandler(handler)
    return handler


def _release(handler: _Capture) -> None:
    logging.getLogger("omnigent.spec.literal_credentials").removeHandler(handler)


def _spec(*servers: MCPServerConfig) -> AgentSpec:
    return AgentSpec(spec_version=1, name="ops-agent", mcp_servers=list(servers))


@pytest.fixture(autouse=True)
def _restore_refusal_switch(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    # monkeypatch restores the switch's prior value after each test.
    monkeypatch.setenv(
        cli.REFUSE_OPERATOR_MCP_LITERAL_CREDENTIALS_ENV,
        os.environ.get(cli.REFUSE_OPERATOR_MCP_LITERAL_CREDENTIALS_ENV, ""),
    )
    yield


def _set_refusal(value: str | None) -> None:
    if value is None:
        os.environ.pop(cli.REFUSE_OPERATOR_MCP_LITERAL_CREDENTIALS_ENV, None)
    else:
        os.environ[cli.REFUSE_OPERATOR_MCP_LITERAL_CREDENTIALS_ENV] = value


def test_literal_credential_fields() -> None:
    for server, expected in _CASES:
        assert literal_credential_fields(server) == expected, server


def test_ordinary_settings_are_not_credentials() -> None:
    for server in _NON_SECRETS:
        assert literal_credential_fields(server) == [], server


def test_auth_settings_that_name_where_to_authenticate_are_not_high_confidence() -> None:
    for server in _AUTH_SETTINGS:
        findings = report_literal_credentials(_spec(server), "a", enforced=True)
        assert not any(finding.high_confidence for finding in findings), server


def test_identity_and_selector_settings_are_not_credentials() -> None:
    server = MCPServerConfig(
        name="a",
        transport="stdio",
        command="x",
        env={
            "AUTH_USERNAME": "svc-mcp-reader-prod-01",
            "AUTH_CLIENT": "svc-mcp-reader-prod-01",
            "AUTH_ROLE": "svc-mcp-reader-prod-01",
            "AUTH_SERVER": "svc-mcp-reader-prod-01",
            "AUTH_HEADER": "svc-mcp-reader-prod-01",
            "AUTH_ENGINE": "svc-mcp-reader-prod-01",
        },
    )
    findings = report_literal_credentials(_spec(server), "a", enforced=True)
    assert not any(finding.high_confidence for finding in findings)


def test_id_valued_settings_are_not_credentials() -> None:
    server = MCPServerConfig(
        name="a",
        transport="stdio",
        command="x",
        env={
            "AUTH_PRINCIPAL": "svc-mcp-reader-prod-01@example-project.iam",
            "AUTH_SERVICE": "mcp-reader-service-prod-01",
            "AUTH_GROUP": "mcp-reader-group-prod-0001",
            "SECRET_VERSION": "projects/123456789/secrets/mcp-reader/versions/3",
            "SECRET_RESOURCE": "projects/123456789/secrets/mcp-reader-token",
        },
    )
    assert literal_credential_fields(server) == []


def test_a_host_name_is_not_token_shaped_but_a_dotted_token_is() -> None:
    def confidence(value: str) -> list[bool]:
        server = MCPServerConfig(
            name="a", transport="stdio", command="x", env={"API_TOKEN": value}
        )
        return [
            finding.high_confidence
            for finding in report_literal_credentials(_spec(server), "a", enforced=False)
        ]

    assert confidence("dev-abc123xyz.us.auth0.com") == [False]
    assert confidence("https://api.example.com/token-endpoint-v1234567") == [False]
    # Placeholder shaped like a signed token: dotted segments with digits and an underscore.
    assert confidence("Abcd1234Efgh5678.Ijkl9012Mnop3456.qrst_7890UVwx") == [True]


def test_only_a_url_password_or_a_token_shaped_value_is_high_confidence() -> None:
    def confidence(server: MCPServerConfig) -> list[bool]:
        return [
            finding.high_confidence
            for finding in report_literal_credentials(_spec(server), "a", enforced=False)
        ]

    assert confidence(MCPServerConfig(name="a", url=f"https://u:{_LITERAL}@mcp.example.com")) == [
        True
    ]
    assert confidence(
        MCPServerConfig(name="a", transport="stdio", command="x", env={"API_TOKEN": _TOKEN})
    ) == [True]
    assert confidence(
        MCPServerConfig(name="a", transport="stdio", command="x", env={"API_TOKEN": _LITERAL})
    ) == [False]
    assert confidence(MCPServerConfig(name="a", url="https://mcp.example.com/sse?auth=sso")) == [
        False
    ]
    # A token as a URL's username is shaped like a long ID there, so it is only logged.
    assert confidence(MCPServerConfig(name="a", url=f"https://{_TOKEN}@mcp.example.com")) == [
        False
    ]
    # A private key in a service-account JSON is high confidence despite the JSON's URLs.
    key_json = (
        '{"type": "service_account", "token_uri": "https://oauth2.example.com/token",'
        ' "private_key": "-----BEGIN '
        + "PRIVATE KEY-----\\nplaceholder\\n-----END "
        + 'PRIVATE KEY-----\\n"}'
    )
    assert confidence(
        MCPServerConfig(
            name="a", transport="stdio", command="x", env={"GOOGLE_CREDENTIALS": key_json}
        )
    ) == [True]


def test_sub_agent_mcp_servers_are_checked() -> None:
    child = AgentSpec(
        spec_version=1,
        name="child",
        mcp_servers=[
            MCPServerConfig(
                name="deep", url="https://mcp.example.com", headers={"Authorization": _TOKEN}
            )
        ],
    )
    parent = AgentSpec(
        spec_version=1,
        name="ops-agent",
        sub_agents=[AgentSpec(spec_version=1, name="mid", sub_agents=[child])],
    )

    findings = report_literal_credentials(parent, "ops-agent", enforced=False)

    assert [(f.server, f.field, f.high_confidence) for f in findings] == [
        ("deep", "headers", True)
    ]


_AGENT_CONFIG = """\
spec_version: 1
name: ops-agent
prompt: test
executor: {type: omnigent, config: {harness: grok}}
os_env: {type: caller_process, cwd: ., sandbox: {type: none}}
tools:
"""

# Inline MCP servers whose env or headers block has no entries, which the parser keeps as None.
_EMPTY_BLOCKS = """\
db:
  type: mcp
  command: x
  env:
    # PGPASSWORD: set by the runner
search:
  type: mcp
  url: https://mcp.example.com
  headers: null
"""


def _agent_source(tmpdir: str, tools: str) -> Path:
    """An agent directory whose config.yaml holds the inline *tools* YAML."""
    source = Path(tmpdir) / "src"
    source.mkdir()
    (source / "config.yaml").write_text(_AGENT_CONFIG + textwrap.indent(tools, "  "))
    return source


def _check(tools: str) -> str | None:
    with tempfile.TemporaryDirectory() as tmpdir:
        bundle_dir = materialize_bundle(_agent_source(tmpdir, tools), Path(tmpdir) / "bundle")
        return cli._check_operator_mcp_literal_credentials(bundle_dir, "ops-agent")


def test_registration_logs_names_only_and_proceeds_by_default() -> None:
    _set_refusal(None)
    handler = _capture()
    try:
        refusal = _check(
            f"search:\n  type: mcp\n  url: https://mcp.example.com\n"
            f"  headers: {{X-Api-Key: {_LITERAL}}}\n"
        )
    finally:
        _release(handler)
    assert refusal is None
    assert handler.messages == [
        f"{LOG_PREFIX} agent=ops-agent server=search field=headers confidence=low enforced=false"
    ]


def test_registration_refuses_a_high_confidence_finding_with_the_switch_on() -> None:
    _set_refusal("1")
    try:
        refusal = _check(f"db:\n  type: mcp\n  command: x\n  env: {{PGPASSWORD: {_TOKEN}}}\n")
        args_refusal = _check(f"cli:\n  type: mcp\n  command: x\n  args: [--api-key={_TOKEN}]\n")
    finally:
        _set_refusal(None)
    assert refusal is not None and "db.env" in refusal and _TOKEN not in refusal
    # stdio args are not expanded, so the hint points them at env.
    assert args_refusal is not None and "move a credential in args to env" in args_refusal


def test_registration_only_logs_a_low_confidence_finding_with_the_switch_on() -> None:
    _set_refusal("1")
    try:
        assert (
            _check(f"db:\n  type: mcp\n  command: x\n  env: {{PGPASSWORD: {_LITERAL}}}\n") is None
        )
    finally:
        _set_refusal(None)


def test_registration_accepts_references_with_the_switch_on() -> None:
    _set_refusal("1")
    try:
        assert (
            _check("db:\n  type: mcp\n  command: x\n  env: {PGPASSWORD: '${PGPASSWORD}'}\n")
            is None
        )
    finally:
        _set_refusal(None)


def test_empty_env_and_null_headers_are_not_findings() -> None:
    for switch in (None, "1"):
        _set_refusal(switch)
        handler = _capture()
        try:
            assert _check(_EMPTY_BLOCKS) is None, switch
        finally:
            _release(handler)
            _set_refusal(None)
        assert handler.messages == [], switch


def test_non_string_yaml_values_are_checked() -> None:
    # With expand_env=False, the parser keeps ints and bools in env as they are.
    _set_refusal("1")
    try:
        refusal = _check(
            f"db:\n  type: mcp\n  command: x\n"
            f"  env: {{PORT: 5432, DEBUG: true, API_TOKEN: {_TOKEN}}}\n"
        )
    finally:
        _set_refusal(None)
    assert refusal is not None and "db.env" in refusal


def test_a_failed_check_warns_by_default_and_refuses_with_the_switch_on() -> None:
    with tempfile.TemporaryDirectory() as tmpdir:
        missing = Path(tmpdir) / "missing"
        _set_refusal(None)
        assert cli._check_operator_mcp_literal_credentials(missing, "ops-agent") is None
        _set_refusal("1")
        try:
            refusal = cli._check_operator_mcp_literal_credentials(missing, "ops-agent")
        finally:
            _set_refusal(None)
    assert refusal is not None and "check for agent 'ops-agent' failed" in refusal


class _RecordingAgentStore:
    """An agent store with no rows that records each agent registered."""

    def __init__(self) -> None:
        self.created: list[str] = []

    def get_by_name(self, name: str) -> None:
        return None

    def create(
        self, *, agent_id: str, name: str, bundle_location: str, description: str | None
    ) -> None:
        self.created.append(name)


class _ArtifactStore:
    def put(self, location: str, data: bytes) -> None:
        pass


def _preregister(tools: str) -> tuple[str | None, list[str]]:
    agent_store = _RecordingAgentStore()
    with tempfile.TemporaryDirectory() as tmpdir:
        agent_id = cli._preregister_agent(
            _agent_source(tmpdir, tools), agent_store, _ArtifactStore(), None
        )
    return agent_id, agent_store.created


def test_preregister_agent_registers_empty_env_and_null_headers() -> None:
    _set_refusal(None)
    agent_id, created = _preregister(_EMPTY_BLOCKS)
    assert agent_id is not None and created == ["ops-agent"]


def test_preregister_agent_skips_a_high_confidence_finding_only_with_the_switch_on() -> None:
    tools = f"db:\n  type: mcp\n  command: x\n  env: {{PGPASSWORD: {_TOKEN}}}\n"
    _set_refusal("1")
    try:
        assert _preregister(tools) == (None, [])
    finally:
        _set_refusal(None)
    agent_id, created = _preregister(tools)
    assert agent_id is not None and created == ["ops-agent"]


def _builtin_bundle_with_mcp(mcp: dict[str, object]) -> bytes:
    config = {
        "spec_version": 1,
        "name": "builtin-ops",
        "prompt": "test",
        "executor": {"type": "omnigent", "config": {"harness": "grok"}},
        "os_env": {"type": "caller_process", "cwd": ".", "sandbox": {"type": "none"}},
    }
    with tempfile.TemporaryDirectory() as tmpdir:
        source = Path(tmpdir) / "src"
        (source / "tools" / "mcp").mkdir(parents=True)
        (source / "config.yaml").write_text(yaml.safe_dump(config, sort_keys=False))
        (source / "tools" / "mcp" / "search.yaml").write_text(yaml.safe_dump(mcp))
        return app._tar_gz_dir(materialize_bundle(source, Path(tmpdir) / "bundle"))


def test_builtin_bundles_are_counted_and_never_refused() -> None:
    _set_refusal("1")
    handler = _capture()
    try:
        app._report_builtin_mcp_literal_credentials(
            "builtin-ops",
            _builtin_bundle_with_mcp(
                {
                    "name": "search",
                    "transport": "http",
                    "url": "https://mcp.example.com/sse",
                    "headers": {"Authorization": _LITERAL},
                }
            ),
        )
        app._report_builtin_mcp_literal_credentials(
            "builtin-ops",
            _builtin_bundle_with_mcp(
                {
                    "name": "search",
                    "transport": "http",
                    "url": "https://mcp.example.com/sse",
                    "headers": {"Authorization": "${MCP_TOKEN}"},
                }
            ),
        )
        # An unloadable bundle is left for the registration itself to report.
        app._report_builtin_mcp_literal_credentials("builtin-ops", b"not a bundle")
    finally:
        _release(handler)
        _set_refusal(None)
    assert handler.messages == [
        f"{LOG_PREFIX} agent=builtin-ops server=search field=headers confidence=low enforced=false"
    ]


def _malformed_builtin_bundle() -> bytes:
    # The MCP file is not valid YAML, and the line the parser rejects holds a literal credential.
    with tempfile.TemporaryDirectory() as tmpdir:
        source = Path(tmpdir) / "src"
        (source / "tools" / "mcp").mkdir(parents=True)
        (source / "config.yaml").write_text(
            "spec_version: 1\nname: builtin-ops\nprompt: test\n"
            "executor: {type: omnigent, config: {harness: grok}}\n"
        )
        (source / "tools" / "mcp" / "search.yaml").write_text(
            f"name: search\nheaders: {{Authorization: [{_LITERAL}\n"
        )
        return app._tar_gz_dir(source)


def test_a_failed_builtin_check_logs_no_source_text(monkeypatch) -> None:
    records: list[logging.LogRecord] = []

    class _All(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            records.append(record)

    handler = _All(level=logging.DEBUG)
    server_logger = logging.getLogger(app._logger.name)
    monkeypatch.setattr(server_logger, "level", logging.DEBUG)
    server_logger.addHandler(handler)
    try:
        app._report_builtin_mcp_literal_credentials("builtin-ops", _malformed_builtin_bundle())
    finally:
        server_logger.removeHandler(handler)

    failures = [r for r in records if "check failed for built-in builtin-ops" in r.getMessage()]
    assert [r.levelno for r in failures] == [logging.WARNING]
    assert all(r.exc_info is None and r.exc_text is None for r in records)
    assert not any(_LITERAL in r.getMessage() for r in records)


@pytest.mark.parametrize("stage", ["create", "cleanup"])
def test_a_temporary_directory_failure_only_warns(monkeypatch, tmp_path, stage: str) -> None:
    import tempfile

    class _FailingDir:
        def __enter__(self) -> str:
            if stage == "create":
                raise OSError("no space left")
            return str(tmp_path)

        def __exit__(self, *exc: object) -> None:
            raise OSError("cleanup failed")

    bundle = _malformed_builtin_bundle()
    monkeypatch.setattr(tempfile, "TemporaryDirectory", _FailingDir)
    records: list[logging.LogRecord] = []

    class _All(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            records.append(record)

    handler = _All(level=logging.DEBUG)
    server_logger = logging.getLogger(app._logger.name)
    monkeypatch.setattr(server_logger, "level", logging.DEBUG)
    server_logger.addHandler(handler)
    try:
        # No running loop, so the scan runs inline, as at CLI startup.
        app._report_builtin_mcp_literal_credentials("builtin-ops", bundle)
    finally:
        server_logger.removeHandler(handler)

    failures = [r for r in records if "check failed for built-in builtin-ops" in r.getMessage()]
    assert [r.getMessage().endswith("(OSError)") for r in failures] == [True]
    assert all(r.exc_info is None for r in records)


def test_builtin_scan_runs_off_the_event_loop(monkeypatch) -> None:
    scanned: list[int] = []
    monkeypatch.setattr(
        app,
        "_scan_builtin_mcp_literal_credentials",
        lambda name, bundle_bytes: scanned.append(threading.get_ident()),
    )

    async def _seed() -> int:
        app._report_builtin_mcp_literal_credentials("builtin-ops", b"bundle")
        return threading.get_ident()

    # asyncio.run joins the default executor before it returns.
    loop_thread = asyncio.run(_seed())

    assert len(scanned) == 1 and scanned[0] != loop_thread


class _NoAgents:
    """An agent store with no rows, so every packaged built-in is seeded."""

    def get_by_name(self, name: str) -> None:
        return None


def test_packaged_builtin_agents_hold_no_literal_mcp_credentials() -> None:
    # Built-ins are only counted at startup, never refused, so a literal credential in a packaged
    # bundle has to fail here instead. This seeds them the way the server seeds them at startup.
    seeded: dict[str, bytes] = {}

    def _record(
        agent_store, artifact_store, agent_cache, *, name: str, bundle_bytes: bytes
    ) -> None:
        seeded[name] = bundle_bytes

    saved_env = {
        key: os.environ.pop(key, None)
        for key in ("OMNIGENT_SEEDED_AGENTS", "OMNIGENT_BUILTIN_AGENT_DIRS")
    }
    original = app._ensure_builtin_agent
    app._ensure_builtin_agent = _record
    try:
        app._ensure_default_agents(_NoAgents(), None, None)
    finally:
        app._ensure_builtin_agent = original
        for key, value in saved_env.items():
            if value is not None:
                os.environ[key] = value

    assert seeded, "no packaged built-in agent was seeded"
    findings = {}
    for name, bundle_bytes in seeded.items():
        with tempfile.TemporaryDirectory() as tmpdir:
            raw_spec = load(bundle_bytes, dest=Path(tmpdir), expand_env=False)
        findings[name] = report_literal_credentials(raw_spec, name, enforced=False)
    assert all(not found for found in findings.values()), findings
