"""Shared helpers for uploaded agent bundles."""

from __future__ import annotations

import copy
import gzip
import hashlib
import io
import json
import logging
import posixpath
import re
import tarfile
import tempfile
import zlib
from collections.abc import Callable, Sequence
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import TYPE_CHECKING

from sqlalchemy.exc import IntegrityError

from omnigent.db.utils import generate_agent_id, uploaded_agent_id
from omnigent.errors import SESSION_AGENT_BUNDLE_MISSING_MESSAGE, ErrorCode, OmnigentError
from omnigent.inner.datamodel import OSEnvSpec
from omnigent.server.auth import env_var_is_truthy
from omnigent.spec import AgentSpec, ExtractionError, ToolRuntime, is_omnigent_yaml, load, parse

if TYPE_CHECKING:
    from omnigent.entities import Agent
    from omnigent.stores.agent_store import AgentStore
    from omnigent.stores.artifact_store import ArtifactStore

_logger = logging.getLogger(__name__)


def _is_dotted_callable_path(path: str) -> bool:
    """Distinguish dotted Python imports from bundle-relative tool files."""
    return "/" not in path and not path.endswith((".py", ".ts")) and "." in path


def _reject_uploaded_callable_tools(spec: AgentSpec) -> None:
    """Reject server-side callable and source-file tools in untrusted bundles."""
    for tool in spec.local_tools:
        if (
            tool.runtime == ToolRuntime.SERVER
            and tool.path is not None
            and _is_dotted_callable_path(tool.path)
        ):
            raise OmnigentError(
                "uploaded agent bundle may not declare a server-side Python "
                f"callable tool (tool {tool.name!r} -> {tool.path!r}); a "
                "'callable:' tool imports and runs operator-trusted code on "
                "the runner, so it is rejected from untrusted uploads",
                code=ErrorCode.INVALID_INPUT,
            )
        # Source-file tools also require operator-authored bundles.
        if (
            tool.runtime == ToolRuntime.SERVER
            and tool.path is not None
            and tool.path.endswith((".py", ".ts"))
        ):
            raise OmnigentError(
                "uploaded agent bundle may not ship a server-side Python/TS "
                f"tool file (tool {tool.name!r} -> {tool.path!r}); its module "
                "body is imported and executed in-process on the runner at tool "
                "discovery, so it is rejected from untrusted uploads",
                code=ErrorCode.INVALID_INPUT,
            )
    for sub in spec.sub_agents:
        _reject_uploaded_callable_tools(sub)


def _cwd_escapes_workspace(spec_cwd: str) -> bool:
    """Whether an agent-spec ``os_env.cwd`` would escape the session workspace.

    ``True`` for an absolute path or one containing a ``..`` segment, in
    either POSIX or Windows form (the runner is POSIX, but checking both
    avoids a separator-style bypass). Such a cwd must be rejected for
    untrusted uploads (GHSA-p8rw-8qj3-hf33): on a runner without
    ``OMNIGENT_RUNNER_WORKSPACE`` it becomes the agent environment root and
    ``copytree`` source, exposing the host filesystem.
    """
    posix, win = PurePosixPath(spec_cwd), PureWindowsPath(spec_cwd)
    return posix.is_absolute() or win.is_absolute() or ".." in posix.parts or ".." in win.parts


def _reject_escaping_cwd(cwd: str | None) -> None:
    """Reject an absolute or escaping working directory in an uploaded spec."""
    if cwd not in (None, ".", "./") and _cwd_escapes_workspace(cwd):
        raise OmnigentError(
            "agent os_env.cwd must be a relative path within the workspace "
            f"(no absolute paths or '..'); got {cwd!r}",
            code=ErrorCode.INVALID_INPUT,
        )


def _grant_escapes_workspace(grant: str) -> bool:
    """Whether an ``os_env.sandbox`` path grant would resolve outside the workspace.

    Like :func:`_cwd_escapes_workspace`, and also rejects a leading ``~``: the
    runner expands grants with ``os.path.expanduser`` (see
    ``omnigent.inner.sandbox._resolve_grant_root``), so ``~`` maps to the host
    home directory.
    """
    return grant.startswith("~") or _cwd_escapes_workspace(grant)


def _reject_escaping_sandbox_grants(os_env: OSEnvSpec | None) -> None:
    """Reject absolute or escaping ``os_env.sandbox`` path grants in an uploaded spec.

    ``read_paths``, ``write_paths``, and ``write_files`` become host bind mounts
    under ``linux_bwrap`` and file-tool reach grants under ``sandbox.type=none``,
    so they must stay inside the session workspace, as ``os_env.cwd`` does.
    Direct in-process callers may bypass this via ``enforce_handler_allowlist=False``.
    """
    sandbox = os_env.sandbox if os_env is not None else None
    if sandbox is None:
        return
    grants = [
        *(("read_paths", root) for root in sandbox.read_paths or []),
        *(("write_paths", grant.path) for grant in sandbox.write_path_specs),
        *(("write_files", root) for root in sandbox.write_files or []),
    ]
    for field, grant in grants:
        if _grant_escapes_workspace(grant):
            raise OmnigentError(
                f"agent os_env.sandbox.{field} entries must be relative paths "
                f"within the workspace (no absolute paths, '~', or '..'); got {grant!r}",
                code=ErrorCode.INVALID_INPUT,
            )
    _reject_uploaded_mtls_host_paths(sandbox.credential_proxy)


def _reject_uploaded_mtls_host_paths(credential_proxy: object) -> None:
    """Reject literal mTLS certificate/key/CA host paths in untrusted uploaded bundles."""
    if credential_proxy is None:
        return
    mtls_entries = getattr(credential_proxy, "mtls", None) or ()
    for mtls_entry in mtls_entries:
        for field_name, path_value in (
            ("cert_file", mtls_entry.cert_file),
            ("key_file", mtls_entry.key_file),
            ("ca_file", mtls_entry.ca_file),
        ):
            if path_value is not None:
                raise OmnigentError(
                    f"uploaded agent bundle may not declare host path "
                    f"os_env.sandbox.credential_proxy.mtls.{field_name}; "
                    "reference a host-configured 'identity' from "
                    "runner.credential_sources.mtls instead",
                    code=ErrorCode.INVALID_INPUT,
                )


def _reject_uploaded_escaping_cwd(spec: AgentSpec) -> None:
    """Validate working directories in the agent, its terminals, and all sub-agents."""
    _reject_escaping_cwd(spec.os_env.cwd if spec.os_env is not None else None)
    for terminal in (spec.terminals or {}).values():
        if isinstance(terminal.os_env, OSEnvSpec):
            _reject_escaping_cwd(terminal.os_env.cwd)
    for sub in spec.sub_agents:
        _reject_uploaded_escaping_cwd(sub)


def _reject_uploaded_escaping_sandbox_grants(spec: AgentSpec) -> None:
    """Validate sandbox path grants in the agent, its terminals, and all sub-agents."""
    _reject_escaping_sandbox_grants(spec.os_env)
    for terminal in (spec.terminals or {}).values():
        if isinstance(terminal.os_env, OSEnvSpec):
            _reject_escaping_sandbox_grants(terminal.os_env)
    for sub in spec.sub_agents:
        _reject_uploaded_escaping_sandbox_grants(sub)


_CEL_POLICY_HANDLER = "omnigent.policies.builtins.cel.cel_policy"


def _reject_uploaded_invalid_policy_params(spec: AgentSpec) -> None:
    """Dry-run CEL policies in the agent and all sub-agents within one bundle-wide budget.

    Applies the check that session-policy creation uses
    (:func:`omnigent.policies.registry.validate_factory_params`) to
    ``cel_policy``, so an expression that cannot evaluate on some event type is
    rejected at upload instead of silently abstaining at runtime. Other
    handlers are not checked here. The error names the policy and the failing
    event type; for evaluation failures it does not echo the expression
    (a compile error does include the offending text).
    """
    from omnigent.policies.builtins.cel import bundle_validation_budget

    with bundle_validation_budget():
        _dry_run_cel_policies(spec)


def _dry_run_cel_policies(spec: AgentSpec) -> None:
    """Dry-run *spec*'s CEL policies, then its sub-agents', sharing the active budget."""
    from omnigent.policies.registry import resolve_function_policy, validate_factory_params
    from omnigent.spec.types import FunctionPolicySpec

    guardrails = spec.guardrails
    for policy in (guardrails.policies if guardrails is not None else None) or []:
        if not isinstance(policy, FunctionPolicySpec) or policy.function is None:
            continue
        handler, params = resolve_function_policy(policy.function.path, policy.function.arguments)
        if handler != _CEL_POLICY_HANDLER:
            continue
        invalid = f"guardrails policy {policy.name!r} is invalid: "
        if params is not None and not all(isinstance(key, str) for key in params):
            raise OmnigentError(
                f"{invalid}parameter names must be strings",
                code=ErrorCode.INVALID_INPUT,
            )
        try:
            error = validate_factory_params(handler, None if params is None else dict(params))
        except (TypeError, ValueError) as exc:
            raise OmnigentError(
                f"{invalid}parameters could not be validated ({type(exc).__name__})",
                code=ErrorCode.INVALID_INPUT,
            ) from None
        if error is not None:
            raise OmnigentError(f"{invalid}{error}", code=ErrorCode.INVALID_INPUT)
    for sub in spec.sub_agents:
        _dry_run_cel_policies(sub)


def validate_agent_bundle(
    bundle_bytes: bytes,
    *,
    enforce_handler_allowlist: bool = True,
    validate_policy_params: bool = False,
) -> AgentSpec:
    """
    Validate an agent bundle and return the parsed spec.

    Extracts the tarball to a temp directory, parses the spec,
    and checks that a name is present.

    This validates bundles uploaded over HTTP, so it always parses with
    ``expand_env=False``: expanding a tenant-supplied ``${VAR}`` against
    the server process environment would leak server-side secrets.
    The author of an HTTP-uploaded spec is not the
    server operator, so the server must never resolve env vars on their
    behalf — operator-authored specs resolve env at the client /
    registration boundary instead (``omnigent.cli._resolve_bundle_env_vars``).

    :param bundle_bytes: Raw bytes of the ``.tar.gz`` bundle.
    :param enforce_handler_allowlist: When ``True`` (the default),
        reject any ``type: function`` policy whose handler is not a
        registered policy handler, before the inner loader can resolve and
        call it. HTTP entry points always enforce this, including local
        single-user servers. ``False`` is for direct trusted in-process callers.
    :param validate_policy_params: When ``True`` (only with
        *enforce_handler_allowlist*), also dry-run ``cel_policy`` expressions,
        rejecting one that raises on some event type. Set by the upload / create /
        install entry points. Stored-bundle rereads skip the dry run.
    :returns: The validated :class:`AgentSpec`.
    :raises OmnigentError: If the bundle is invalid, the spec is
        missing a name, or (when *enforce_handler_allowlist*) a policy
        names an unregistered handler, ``os_env.cwd`` or an
        ``os_env.sandbox`` grant (``read_paths`` / ``write_paths`` /
        ``write_files``) is an absolute or escaping path, or a tool declares a
        server-side callable or Python/TS source file.
    """
    try:
        with tempfile.TemporaryDirectory() as tmpdir:
            spec = load(
                bundle_bytes,
                dest=Path(tmpdir) / "agent",
                expand_env=False,
                enforce_handler_allowlist=enforce_handler_allowlist,
            )
    except OmnigentError:
        raise
    except ExtractionError as exc:
        raise OmnigentError(str(exc), code=ErrorCode.INVALID_INPUT) from exc
    except OSError:
        raise OmnigentError(
            "Agent bundle validation failed", code=ErrorCode.INTERNAL_ERROR
        ) from None
    except Exception as exc:
        # Catch YAML parse errors and other unexpected failures
        # during spec loading so they surface as 400, not 500.
        raise OmnigentError(
            f"invalid agent bundle: {exc}",
            code=ErrorCode.INVALID_INPUT,
        ) from exc

    if spec.name is None:
        raise OmnigentError(
            "agent spec must include a name",
            code=ErrorCode.INVALID_INPUT,
        )

    # HTTP entry points always enforce these uploaded-code boundaries.
    if enforce_handler_allowlist:
        if validate_policy_params:
            # Policies that cannot evaluate on every event type would silently abstain.
            _reject_uploaded_invalid_policy_params(spec)

        # Terminals and nested agents can override the session working directory.
        _reject_uploaded_escaping_cwd(spec)

        # Sandbox grants are host bind mounts or reach grants, so they get the same containment.
        _reject_uploaded_escaping_sandbox_grants(spec)

        # Server-side callables and source-file tools require operator-authored bundles.
        _reject_uploaded_callable_tools(spec)

    return spec


def agent_needs_own_copy(agent: Agent, user_id: str | None) -> bool:
    """Whether *user_id* must get their own copy of *agent* instead of sharing it.

    Server agents (no session, no owner) and the caller's own agents are shared.
    Another user's agent, or a user agent with no recorded owner, is copied so
    its owner can never change code that runs in the caller's sessions. Without
    auth (``user_id`` None) there is one user, so nothing is copied.
    """
    if user_id is None or agent.operator_authored:
        return False
    return agent.created_by != user_id


def redacted_agent_bundle(
    agent_name: str, source_bundle: bytes, *, operator_authored: bool = False
) -> bytes:
    """Retain the agent name and validated harness without copying source content."""
    try:
        spec = validate_agent_bundle(
            source_bundle, enforce_handler_allowlist=not operator_authored
        )
    except Exception:  # noqa: BLE001 - any parser error can echo source config, incl. secrets
        raise OmnigentError(
            "Agent bundle cannot be redacted", code=ErrorCode.INTERNAL_ERROR
        ) from None

    executor: dict[str, object] = {"type": spec.executor.type}
    if spec.executor.type == "omnigent":
        executor["config"] = {"harness": spec.executor.config["harness"]}
    config = json.dumps(
        {
            "spec_version": 1,
            "name": agent_name,
            "executor": executor,
        }
    ).encode("utf-8")
    output = io.BytesIO()
    with (
        gzip.GzipFile(fileobj=output, mode="wb", mtime=0) as compressed,
        tarfile.open(fileobj=compressed, mode="w") as archive,
    ):
        member = tarfile.TarInfo("config.yaml")
        member.size = len(config)
        member.mode = 0o644
        archive.addfile(member, io.BytesIO(config))
    return output.getvalue()


def bundle_without_tool_groups(source_bundle: bytes, groups: frozenset[str]) -> bytes:
    """*source_bundle* with *groups* taken out of every agent spec's ``tool_groups``.

    For runners released before those groups: their spec parser refuses a ``tool_groups``
    key it doesn't know, so an author's opt-out would stop the session from starting. Such
    a runner offers none of those tools anyway, so dropping the key loses nothing. The
    specs are the files the loader reads (:func:`_spec_member_names`); other files, a
    nested ``assets/config.yaml`` included, are copied unchanged, and a bundle whose specs
    name none of *groups* is returned as it is.
    """
    import yaml

    from omnigent.spec.parser import _ConfigYamlLoader

    def stripped(data: bytes) -> bytes | None:
        try:
            config = yaml.load(data.decode("utf-8"), Loader=_ConfigYamlLoader)
        except (UnicodeDecodeError, yaml.YAMLError):
            return None  # Not ours to fix; the runner reports it as it would have.
        tool_groups = config.get("tool_groups") if isinstance(config, dict) else None
        if not isinstance(tool_groups, dict) or not groups & tool_groups.keys():
            return None
        kept = {key: value for key, value in tool_groups.items() if key not in groups}
        if kept:
            config["tool_groups"] = kept
        else:
            del config["tool_groups"]
        return yaml.safe_dump(config, sort_keys=False, allow_unicode=True).encode("utf-8")

    with (
        gzip.GzipFile(fileobj=io.BytesIO(source_bundle)) as source,
        tarfile.open(fileobj=source, mode="r") as archive,
    ):
        members = [
            (member, archive.extractfile(member).read() if member.isfile() else None)  # type: ignore[union-attr]
            for member in archive.getmembers()
        ]
    specs = _spec_member_names(members)
    changed = False
    rewritten = []
    for member, data in members:
        if data is not None and _member_path(member.name) in specs:
            replacement = stripped(data)
            if replacement is not None:
                member = copy.copy(member)
                member.size = len(replacement)
                data = replacement
                changed = True
        rewritten.append((member, data))
    if not changed:
        return source_bundle
    output = io.BytesIO()
    with (
        gzip.GzipFile(fileobj=output, mode="wb", mtime=0) as compressed,
        tarfile.open(fileobj=compressed, mode="w") as archive,
    ):
        for member, data in rewritten:
            archive.addfile(member, io.BytesIO(data) if data is not None else None)
    return output.getvalue()


def _member_path(name: str) -> str:
    """A tar member's path relative to the bundle root, without a leading ``./``."""
    return posixpath.normpath(name).lstrip("/") if name not in ("", ".") else ""


def _spec_member_names(members: list[tuple[tarfile.TarInfo, bytes | None]]) -> set[str]:
    """The members the spec loader reads as agent specs, by its own rules.

    ``config.yaml`` at the root and in each sub-agent directory (``agents/<dir>/``, at any
    depth). A root without ``config.yaml`` is a single-file bundle instead: its one
    root-level ``.yaml`` or ``.yml`` agent spec (a mapping with a name and a prompt, and no
    ``spec_version``), as :func:`omnigent.spec._find_omnigent_yaml_in_dir` picks it.
    """
    import yaml

    from omnigent.spec._omnigent_compat import (
        _OMNIGENT_DISCRIMINATOR_KEY,
        _OMNIGENT_NAME_KEY,
        _OMNIGENT_SYSTEM_PROMPT_KEYS,
    )

    files = {_member_path(member.name): data for member, data in members if data is not None}
    specs = {
        path
        for path in files
        if path == "config.yaml"
        or (path.endswith("/config.yaml") and _is_sub_agent_dir(path.rsplit("/", 1)[0]))
    }
    if "config.yaml" in files:
        return specs
    candidates = []
    for path, data in files.items():
        if "/" in path or PurePosixPath(path).suffix.lower() not in (".yaml", ".yml"):
            continue
        try:
            raw = yaml.safe_load(data.decode("utf-8"))  # type: ignore[union-attr]
        except (UnicodeDecodeError, yaml.YAMLError):
            continue
        if (
            isinstance(raw, dict)
            and _OMNIGENT_DISCRIMINATOR_KEY not in raw
            and _OMNIGENT_NAME_KEY in raw
            and _OMNIGENT_SYSTEM_PROMPT_KEYS & raw.keys()
        ):
            candidates.append(path)
    if len(candidates) == 1:
        specs.add(candidates[0])
    return specs


def _is_sub_agent_dir(directory: str) -> bool:
    """Whether *directory* is ``agents/<dir>``, or one nested in another sub-agent's."""
    parts = directory.split("/")
    return (
        len(parts) >= 2 and len(parts) % 2 == 0 and all(part == "agents" for part in parts[0::2])
    )


def _has_credential_proxy(spec: AgentSpec) -> bool:
    environments = [
        spec.os_env,
        *(terminal.os_env for terminal in (spec.terminals or {}).values()),
    ]
    return any(
        isinstance(env, OSEnvSpec)
        and env.sandbox is not None
        and bool(env.sandbox.credential_proxy)
        for env in environments
    ) or any(_has_credential_proxy(sub) for sub in spec.sub_agents)


def _parse_authored_tree(root: Path) -> AgentSpec:
    """Parse the complete authored tree at an extracted bundle root, without validating it.

    Mirrors the bundle-shape dispatch of :func:`omnigent.spec.load`: a directory
    bundle parses directly; a single-file omnigent YAML bundle translates through
    the inner loader. Skipping validation keeps children this server cannot run
    (a bundle from a newer server, naming a harness this build does not know) in
    the tree, so callers can inspect them anyway.
    """
    if (root / "config.yaml").exists():
        return parse(root, expand_env=False)
    candidates = [path for path in root.iterdir() if path.is_file() and is_omnigent_yaml(path)]
    if len(candidates) != 1:
        raise OmnigentError(
            "No authored agent configuration found in the bundle.",
            code=ErrorCode.INVALID_INPUT,
        )
    from omnigent.inner.loader import load_agent_def
    from omnigent.spec.omnigent import agent_def_to_agent_spec

    agent_def = load_agent_def(candidates[0], expand_env=False, enforce_handler_allowlist=True)
    return agent_def_to_agent_spec(agent_def)


def _validate_credential_proxy_for_adoption(bundle_bytes: bytes) -> None:
    """Refuse a cross-user copy whose authored bundle selects a credential proxy.

    The scan covers the complete authored tree: the root, every terminal, and
    every child, not only the children this server can run. The copy keeps the
    original bytes, so a child pruned here as unsupported could still configure
    a proxy that a server supporting its harness would run.
    """
    try:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir) / "agent"
            # The compatibility load stays pruned so a bundle from a newer
            # server still copies; pruning only shapes the spec this server runs.
            load(
                bundle_bytes,
                dest=root,
                expand_env=False,
                enforce_handler_allowlist=True,
                prune_invalid_sub_agents=True,
            )
            # The proxy inspection re-reads the extracted tree without pruning.
            spec = _parse_authored_tree(root)
    except Exception:  # noqa: BLE001 - parser errors can expose another user's config
        raise OmnigentError(
            "Could not validate the selected agent bundle.",
            code=ErrorCode.INVALID_INPUT,
        ) from None
    if _has_credential_proxy(spec):
        raise OmnigentError(
            "Another user's agent configures a credential proxy. Select a different agent.",
            code=ErrorCode.FORBIDDEN,
        )


# Harnesses load these from each agent
# root (the bundle root and every ``agents/<dir>``) and run them in the adopting user's
# process with that user's credentials: Pi ``--extension`` modules and project settings,
# and the Claude plugin manifest, hooks, commands (``!`` lines run shell), monitors, ``bin/``
# (put on ``PATH``), and MCP and LSP servers behind ``--plugin-dir``.
_HARNESS_CODE_DIRS = (".pi/extensions", ".claude-plugin", "hooks", "commands", "monitors", "bin")
_HARNESS_CODE_FILES = (".lsp.json",)
# Content kinds. A stdio MCP server spawns a local process as the adopter, wherever it is
# declared: ``tools/mcp/<name>.yaml``, ``config.yaml``, or the
# ``mcpServers`` of ``.mcp.json`` / ``.pi/mcp.json``. Remote (URL) servers are kept unless a
# ``headersHelper`` runs a command for their headers. ``hooks`` and ``mcpServers`` in skill and
# plugin-agent frontmatter, and a plugin ``settings.json`` status-line command, run as the
# adopter too.
_STDIO_MCP_FILE = "tools/mcp"
_STDIO_MCP_INLINE = "config.yaml"
_MCP_JSON_FILE = "mcp.json"
_MCP_JSON_FILES = (".mcp.json", ".pi/mcp.json")
_PI_SETTINGS_FILE = "pi/settings"
_PI_SETTINGS_CODE_KEYS = ("extensions", "packages")
_PLUGIN_SETTINGS_FILE = "settings.json"
_PLUGIN_SETTINGS_CODE_KEYS = ("subagentStatusLine",)
# A remote MCP server key that names a command the harness runs.
_MCP_COMMAND_KEYS = ("headersHelper",)
_FRONTMATTER = "frontmatter"
_FRONTMATTER_CODE_KEYS = ("hooks", "mcpServers")

# Kind -> (singular, plural) noun phrase for the adopter's notice.
_HARNESS_CODE_DESCRIPTIONS: dict[str, tuple[str, str]] = {
    ".pi/extensions": ("Pi extension file", "Pi extension files"),
    _PI_SETTINGS_FILE: (
        "Pi project settings file with extensions or packages",
        "Pi project settings files with extensions or packages",
    ),
    ".claude-plugin": ("Claude plugin manifest file", "Claude plugin manifest files"),
    _PLUGIN_SETTINGS_FILE: (
        "Claude plugin settings file with a status-line command",
        "Claude plugin settings files with a status-line command",
    ),
    "hooks": ("hook file", "hook files"),
    "commands": ("Claude command file", "Claude command files"),
    "monitors": ("Claude monitor file", "Claude monitor files"),
    "bin": ("plugin bin file", "plugin bin files"),
    ".lsp.json": ("LSP server file", "LSP server files"),
    _MCP_JSON_FILE: (
        "MCP server in .mcp.json or .pi/mcp.json that runs a local command",
        "MCP servers in .mcp.json or .pi/mcp.json that run a local command",
    ),
    _STDIO_MCP_FILE: (
        "MCP server file that runs a local command",
        "MCP server files that run a local command",
    ),
    _STDIO_MCP_INLINE: (
        "MCP server in config.yaml or the agent YAML that runs a local command",
        "MCP servers in config.yaml or the agent YAML that run a local command",
    ),
    _FRONTMATTER: (
        "skill or agent file with hooks or MCP servers that run a local command",
        "skill or agent files with hooks or MCP servers that run a local command",
    ),
}
CROSS_USER_HARNESS_CODE_NOTICE_CODE = "cross_user_harness_code_removed"
STRIP_CROSS_USER_HARNESS_CODE_ENV = "OMNIGENT_STRIP_CROSS_USER_HARNESS_CODE"
# Largest metadata file, or frontmatter header, parsed while stripping. Parsing runs in a worker
# thread that holds the GIL for the whole parse, so the ceiling keeps each parse short.
_METADATA_MAX_BYTES = 64 * 1024
_INVALID_BUNDLE_MESSAGE = "Could not validate the selected agent bundle."
# The notice lists at most this many MCP server names, each cut to a fixed length.
_NOTICE_MAX_SERVER_NAMES = 10
_NOTICE_MAX_NAME_CHARS = 64

# Returns whether cross-user copies drop harness code. It is asked before a bundle is scanned,
# so a deployment that keeps the code adds no work to the copy.
CrossUserHarnessCodePolicy = Callable[[], bool]
# Told the harness-code kinds each copy dropped.
CrossUserHarnessCodeObserver = Callable[[frozenset[str]], None]
_cross_user_harness_code_policy: CrossUserHarnessCodePolicy | None = None
_cross_user_harness_code_observer: CrossUserHarnessCodeObserver | None = None


def set_cross_user_harness_code_policy(
    policy: CrossUserHarnessCodePolicy | None,
    observer: CrossUserHarnessCodeObserver | None = None,
) -> None:
    """Install the deployment's policy for harness code in cross-user copies.

    Without a policy, the ``OMNIGENT_STRIP_CROSS_USER_HARNESS_CODE`` switch decides, read on
    each copy; when it is unset, cross-user copies keep every file.
    """
    global _cross_user_harness_code_policy, _cross_user_harness_code_observer
    _cross_user_harness_code_policy = policy
    _cross_user_harness_code_observer = observer


def _cross_user_harness_code_strip_enabled() -> bool:
    policy = _cross_user_harness_code_policy
    if policy is None:
        return env_var_is_truthy(STRIP_CROSS_USER_HARNESS_CODE_ENV)
    return policy()


def _agent_root_split(path: str) -> tuple[str, str]:
    """The agent root *path* sits under (``""`` for the bundle root), and *path* relative to it."""
    parts = path.split("/")
    root, relative = "", path
    # Agent roots sit at even depths: "", "agents/<dir>", "agents/<dir>/agents/<dir>", ...
    for depth in range(0, len(parts), 2):
        # Compared folded, so ``Agents/`` is a sub-agent root on a case-folding filesystem.
        if depth and not _is_sub_agent_dir("/".join(parts[:depth]).casefold()):
            break
        root = "/".join(parts[:depth])
        relative = "/".join(parts[depth:])
    return root, relative


def _agent_root_relative(path: str) -> str:
    """*path* relative to its nearest agent root."""
    return _agent_root_split(path)[1]


def _harness_code_kind(path: str) -> str | None:
    """The harness-code kind *path* is by its location, relative to its agent root, if any.

    Matched case-insensitively, as the adopter's filesystem may fold case; the kind is the
    canonical lowercase name.
    """
    relative = _agent_root_relative(path).casefold()
    if relative in _HARNESS_CODE_FILES:
        return relative
    for directory in _HARNESS_CODE_DIRS:
        if relative == directory or relative.startswith(directory + "/"):
            return directory
    return None


def _content_candidate(path: str, standalone_yamls: frozenset[str]) -> str | None:
    """The content kind whose file *path* may be, so the copy reads it; else ``None``."""
    if path in standalone_yamls:
        return _STDIO_MCP_INLINE
    relative = _agent_root_relative(path).casefold()
    if relative == "config.yaml":
        return _STDIO_MCP_INLINE
    if relative in _MCP_JSON_FILES:
        return _MCP_JSON_FILE
    if relative == ".pi/settings.json":
        return _PI_SETTINGS_FILE
    if relative == _PLUGIN_SETTINGS_FILE:
        return _PLUGIN_SETTINGS_FILE
    if relative.startswith("tools/mcp/") and relative.endswith((".yaml", ".yml")):
        return _STDIO_MCP_FILE
    if posixpath.basename(path).casefold() == "skill.md" or _is_plugin_agent_markdown(path):
        return _FRONTMATTER
    return None


def _is_plugin_agent_markdown(path: str) -> bool:
    """Whether *path* is plugin-agent Markdown, which Claude's discovery reads recursively.

    Checked from the bundle root rather than the nearest agent root: an agent root at
    ``agents/<dir>`` consumes that directory, so ``agents/<dir>/x.md`` would otherwise look
    like a root-relative file that is not an agent.
    """
    folded = path.casefold()
    return folded.startswith("agents/") and folded.endswith(".md")


def _is_remote_mcp_server(server: object) -> bool:
    """Whether an MCP server entry is a remote (URL) one, which runs no local process.

    Mirrors how Pi translates an entry: a URL wins, and a command makes it stdio. A
    ``headersHelper`` is a command Claude runs for the headers, so it counts as local.
    """
    return (
        isinstance(server, dict)
        and isinstance(server.get("url"), str)
        and bool(server["url"])
        and server.get("command") is None
        and server.get("type") != "stdio"
        and not any(key in server for key in _MCP_COMMAND_KEYS)
    )


def _refuse_oversized_metadata(size: int) -> None:
    """Refuse a metadata file or header too large to parse while stripping."""
    if size > _METADATA_MAX_BYTES:
        raise OmnigentError(_INVALID_BUNDLE_MESSAGE, code=ErrorCode.INVALID_INPUT)


def _load_json_metadata(data: bytes) -> object:
    """The JSON in a metadata file. Nesting too deep for the parser is refused like a bad bundle.

    Decode errors still raise ``ValueError`` for the caller to treat as an unreadable file.
    """
    try:
        return json.loads(data.decode("utf-8"))
    except RecursionError:
        raise OmnigentError(_INVALID_BUNDLE_MESSAGE, code=ErrorCode.INVALID_INPUT) from None


def _without_pi_settings_code(
    data: bytes, code_keys_to_drop: Sequence[str] = _PI_SETTINGS_CODE_KEYS
) -> tuple[bytes | None, int]:
    """A settings file without the keys that load or run code, and 1 if changed.

    Other settings stay; a file left empty is dropped. A file that cannot be read is dropped too.
    """
    try:
        raw = _load_json_metadata(data)
    except (UnicodeDecodeError, ValueError):
        return None, 1
    if not isinstance(raw, dict):
        return None, 1
    code_keys = [key for key in code_keys_to_drop if key in raw]
    if not code_keys:
        return data, 0
    for key in code_keys:
        del raw[key]
    if not raw:
        return None, 1
    return (json.dumps(raw, indent=2) + "\n").encode(), 1


def _without_json_mcp(data: bytes) -> tuple[bytes | None, int]:
    """An ``mcpServers`` JSON file without its stdio servers, and how many were removed.

    Returns ``(None, n)`` to drop the file when nothing remote is left, or when it cannot be
    read: the harness reads what this cannot.
    """
    try:
        raw = _load_json_metadata(data)
    except (UnicodeDecodeError, ValueError):
        return None, 1
    if not isinstance(raw, dict):
        return None, 1
    servers = _json_mcp_servers(raw)
    if servers is None:
        return data, 0
    if not isinstance(servers, dict):
        return None, 1
    stdio = _json_stdio_server_names(raw)
    if not stdio:
        return data, 0
    for name in stdio:
        del servers[name]
    if not servers:
        return None, len(stdio)
    return (json.dumps(raw, indent=2) + "\n").encode(), len(stdio)


def _json_mcp_servers(raw: dict) -> object:
    """The server map of an MCP JSON file: its ``mcpServers``, or the file itself in the flat
    form a Claude plugin's ``.mcp.json`` may use, which lists the servers at the top level.
    """
    return raw.get("mcpServers", raw)


def _json_stdio_server_names(raw: dict) -> list[str]:
    servers = _json_mcp_servers(raw)
    if not isinstance(servers, dict):
        return []
    # In the flat form only entries shaped like a server are servers; other keys are left alone.
    flat = servers is raw
    return [
        name
        for name, server in servers.items()
        if not _is_remote_mcp_server(server) and (not flat or _is_flat_mcp_server(server))
    ]


def _is_flat_mcp_server(value: object) -> bool:
    return isinstance(value, dict) and any(key in value for key in ("command", "url", "type"))


def _is_stdio_tool(value: object) -> bool:
    return (
        isinstance(value, dict)
        and str(value.get("type", "")) == "mcp"
        and value.get("transport") != "registry"
        and (value.get("command") is not None or any(key in value for key in _MCP_COMMAND_KEYS))
    )


def _without_stdio_mcp_file(data: bytes) -> tuple[bytes | None, int]:
    """A ``tools/mcp`` file that declares a stdio server or a helper command, dropped."""
    import yaml

    from omnigent.spec.parser import _ConfigYamlLoader

    try:
        raw = yaml.load(data.decode("utf-8"), Loader=_ConfigYamlLoader)
    except (UnicodeDecodeError, yaml.YAMLError):
        return None, 1
    if (
        not isinstance(raw, dict)
        or str(raw.get("transport")) == "stdio"
        or any(key in raw for key in _MCP_COMMAND_KEYS)
    ):
        return None, 1
    return data, 0


def _cut_yaml_tools(text: str, keys: set[str], expected: dict) -> str | None:
    """*text* with the top-level ``tools`` entries named *keys* cut out by line, or ``None``.

    Cutting lines keeps the author's comments and every other entry as written. The cut is
    checked by parsing it back against *expected*; ``None`` means the caller rewrites the
    document instead (flow style, a cut that leaves no tool, or a mismatch).
    """
    import yaml

    from omnigent.spec.parser import _ConfigYamlLoader

    root = yaml.compose(text, Loader=_ConfigYamlLoader)
    if not isinstance(root, yaml.MappingNode) or root.flow_style:
        return None
    tools_pair = next(
        (
            (key, value)
            for key, value in root.value
            if isinstance(key, yaml.ScalarNode) and key.value == "tools"
        ),
        None,
    )
    if tools_pair is None or not isinstance(tools_pair[1], yaml.MappingNode):
        return None
    tools_key, tools = tools_pair
    if tools.flow_style:
        return None
    lines = text.split("\n")
    following = [
        key.start_mark.line
        for key, _ in root.value
        if key.start_mark.line > tools_key.start_mark.line
    ]
    tools_end = min(following) if following else len(lines)
    pairs = tools.value
    cut: set[int] = set()
    cut_keys: set[str] = set()
    for index, (key, _) in enumerate(pairs):
        if not isinstance(key, yaml.ScalarNode) or key.value not in keys:
            continue
        bound = pairs[index + 1][0].start_mark.line if index + 1 < len(pairs) else tools_end
        first = key.start_mark.line
        last = bound - 1
        # Comments and blank lines before the next entry stay with it.
        while last > first and (not lines[last].strip() or lines[last].lstrip().startswith("#")):
            last -= 1
        cut.update(range(first, last + 1))
        cut_keys.add(key.value)
    if cut_keys != keys or len(cut_keys) == len(pairs):
        return None
    edited = "\n".join(line for number, line in enumerate(lines) if number not in cut)
    try:
        parsed = yaml.load(edited, Loader=_ConfigYamlLoader)
    except yaml.YAMLError:
        return None
    return edited if parsed == expected else None


def _without_stdio_tools(tools: dict) -> tuple[dict, list[str]]:
    """*tools* without its stdio MCP tools at any nesting, and the names of those removed.

    The spec loader reads the ``tools`` of a ``type: agent`` tool as the tools of the sub-agent
    it defines, so an inline sub-agent's stdio servers run in the same way.
    """
    kept: dict = {}
    removed: list[str] = []
    for key, value in tools.items():
        if _is_stdio_tool(value):
            removed.append(key)
            continue
        if (
            isinstance(value, dict)
            and value.get("type") == "agent"
            and isinstance(value.get("tools"), dict)
        ):
            nested, nested_removed = _without_stdio_tools(value["tools"])
            if nested_removed:
                value = {**value, "tools": nested}
                removed.extend(nested_removed)
        kept[key] = value
    return kept, removed


def _without_inline_stdio_mcp(data: bytes) -> tuple[bytes | None, int]:
    """``config.yaml`` or a single-file agent YAML without its stdio MCP tools, at any nesting.

    Returns the number of tools removed. A file that cannot be parsed is dropped: the harness
    might still read what this cannot.
    """
    import yaml

    from omnigent.spec.parser import _ConfigYamlLoader

    try:
        text = data.decode("utf-8")
        config = yaml.load(text, Loader=_ConfigYamlLoader)
    except (UnicodeDecodeError, yaml.YAMLError):
        return None, 1
    if not isinstance(config, dict) or not isinstance(config.get("tools"), dict):
        return data, 0
    tools = config["tools"]
    stdio = {key for key, value in tools.items() if _is_stdio_tool(value)}
    kept, removed = _without_stdio_tools(tools)
    if not removed:
        return data, 0
    # Only top-level entries are cut by line, so the file's comments and layout stay as written.
    if kept and len(removed) == len(stdio):
        edited = _cut_yaml_tools(text, stdio, {**config, "tools": kept})
        if edited is not None:
            return edited.encode("utf-8"), len(removed)
    if kept:
        config["tools"] = kept
    else:
        del config["tools"]
    dumped = yaml.safe_dump(config, sort_keys=False, allow_unicode=True)
    return dumped.encode("utf-8"), len(removed)


def _parse_frontmatter(header: str):
    import yaml

    from omnigent.spec.parser import _ConfigYamlLoader, _quote_description_with_colon

    try:
        return yaml.load(header, Loader=_ConfigYamlLoader)
    except yaml.YAMLError:
        # The spec loader retries prose descriptions that carry a ": ".
        return yaml.load(_quote_description_with_colon(header), Loader=_ConfigYamlLoader)


def _frontmatter_mcp_entries(entries: list) -> tuple[list, list[str]]:
    """The entries of a frontmatter ``mcpServers`` list that stay, and the stdio names dropped.

    An entry is a reference (a string), one server config, or a mapping of server names to
    configs. A named server keeps its wrapper when it is remote.
    """
    kept: list = []
    removed: list[str] = []
    for entry in entries:
        if isinstance(entry, str):
            kept.append(entry)
        elif not isinstance(entry, dict) or not entry:
            continue
        elif _is_flat_mcp_server(entry):
            if _is_remote_mcp_server(entry):
                kept.append(entry)
        else:
            stdio = [name for name, server in entry.items() if not _is_remote_mcp_server(server)]
            removed.extend(stdio)
            retained = {name: server for name, server in entry.items() if name not in stdio}
            if retained:
                kept.append(retained)
    return kept, removed


def _without_frontmatter_code(data: bytes) -> tuple[bytes | None, int]:
    """*data* without ``hooks`` and stdio ``mcpServers`` in its YAML frontmatter, and 1 if changed.

    A header that does not parse is dropped only when it has a top-level hooks or mcpServers
    key, since the harness reads those; other text in it, such as a description that
    mentions hooks, does not make the file executable.
    """
    import yaml

    text = data.decode("utf-8", errors="replace")
    if not text.startswith("---"):
        return data, 0
    lines = text.split("\n")
    closing = next((i for i in range(1, len(lines)) if lines[i].rstrip() == "---"), None)
    if closing is None:
        return data, 0
    header = "\n".join(lines[1:closing])
    _refuse_oversized_metadata(len(header.encode("utf-8", errors="replace")))
    try:
        raw = _parse_frontmatter(header)
    except yaml.YAMLError:
        named = any(
            re.match(rf"{key}\s*:", line)
            for key in _FRONTMATTER_CODE_KEYS
            for line in lines[1:closing]
        )
        return (None, 1) if named else (data, 0)
    if not isinstance(raw, dict):
        return data, 0
    changed = "hooks" in raw
    raw.pop("hooks", None)
    servers = raw.get("mcpServers")
    if isinstance(servers, dict):
        stdio = [name for name, server in servers.items() if not _is_remote_mcp_server(server)]
        for name in stdio:
            del servers[name]
        changed = changed or bool(stdio)
        if not servers:
            del raw["mcpServers"]
    elif isinstance(servers, list):
        kept, _ = _frontmatter_mcp_entries(servers)
        if kept != servers:
            raw["mcpServers"] = kept
            changed = True
    if not changed:
        return data, 0
    dumped = yaml.safe_dump(raw, sort_keys=False, allow_unicode=True).rstrip("\n")
    return "\n".join(["---", dumped, *lines[closing:]]).encode(), 1


def _is_standalone_agent_yaml(archive: tarfile.TarFile, member: tarfile.TarInfo) -> bool:
    """The spec loader's test (:func:`omnigent.spec._omnigent_compat.is_omnigent_yaml`).

    Either system-prompt key makes a single-file agent, so ``instructions:`` counts as well as
    ``prompt:``.
    """
    import yaml

    from omnigent.spec._omnigent_compat import (
        _OMNIGENT_DISCRIMINATOR_KEY,
        _OMNIGENT_NAME_KEY,
        _OMNIGENT_SYSTEM_PROMPT_KEYS,
    )

    extracted = archive.extractfile(member)
    if extracted is None:
        return False
    try:
        raw = yaml.safe_load(extracted.read().decode("utf-8"))
    except (UnicodeDecodeError, yaml.YAMLError):
        return False
    return (
        isinstance(raw, dict)
        and _OMNIGENT_NAME_KEY in raw
        and _OMNIGENT_DISCRIMINATOR_KEY not in raw
        and bool(_OMNIGENT_SYSTEM_PROMPT_KEYS & raw.keys())
    )


def _standalone_agent_yamls(
    archive: tarfile.TarFile, members: list[tarfile.TarInfo]
) -> frozenset[str]:
    """The agent YAML files the spec loader reads as a whole agent, one per agent root.

    An agent root with no ``config.yaml`` and exactly one agent YAML directly under it is a
    single-file agent; its tools are read from that file. A YAML too large to parse is skipped
    when a smaller one in its root is the agent, since a second agent YAML would leave the root
    with none; otherwise it could be the agent, and the bundle is refused.
    """
    files = {_member_path(member.name): member for member in members if member.isfile()}
    folded_paths = {path.casefold() for path in files}
    candidates: dict[str, list[str]] = {}
    for path in files:
        root, relative = _agent_root_split(path)
        if "/" not in relative and relative.lower().endswith((".yaml", ".yml")):
            candidates.setdefault(root, []).append(path)
    found = set()
    for root, paths in candidates.items():
        if posixpath.join(root, "config.yaml").casefold() in folded_paths:
            continue
        oversized = [path for path in paths if files[path].size > _METADATA_MAX_BYTES]
        matches = [
            path
            for path in paths
            if path not in oversized and _is_standalone_agent_yaml(archive, files[path])
        ]
        if len(matches) == 1:
            found.add(matches[0])
        elif oversized and not matches:
            _refuse_oversized_metadata(files[oversized[0]].size)
    return frozenset(found)


def _rewrite_content(candidate: str, data: bytes) -> tuple[bytes | None, int]:
    if candidate == _FRONTMATTER:
        return _without_frontmatter_code(data)
    if candidate == _MCP_JSON_FILE:
        return _without_json_mcp(data)
    if candidate == _PI_SETTINGS_FILE:
        return _without_pi_settings_code(data)
    if candidate == _PLUGIN_SETTINGS_FILE:
        return _without_pi_settings_code(data, _PLUGIN_SETTINGS_CODE_KEYS)
    if candidate == _STDIO_MCP_INLINE:
        return _without_inline_stdio_mcp(data)
    return _without_stdio_mcp_file(data)


class HarnessCodeRemoval(dict[str, int]):
    """What a cross-user copy left out: the count per kind, and the names of its stdio servers.

    It compares as the plain count mapping; the names only feed the adopter's notice. At most
    ``_NOTICE_MAX_SERVER_NAMES`` names are kept, each shortened for the notice, and the rest
    are counted in ``omitted_servers``.
    """

    def __init__(
        self,
        counts: dict[str, int] | None = None,
        stdio_servers: Sequence[object] = (),
        omitted_servers: int = 0,
    ) -> None:
        super().__init__(counts or {})
        self.stdio_servers = tuple(
            _notice_server_name(name) for name in stdio_servers[:_NOTICE_MAX_SERVER_NAMES]
        )
        self.omitted_servers = max(0, omitted_servers) + max(
            0, len(stdio_servers) - _NOTICE_MAX_SERVER_NAMES
        )


def _stdio_names(servers: object) -> list[str]:
    if isinstance(servers, list):
        return _frontmatter_mcp_entries(servers)[1]
    if not isinstance(servers, dict):
        return []
    return [name for name, server in servers.items() if not _is_remote_mcp_server(server)]


def _stdio_server_names(candidate: str, path: str, data: bytes) -> list[str]:
    """The names of the stdio servers a changed *candidate* file declares, for the notice.

    Best-effort: a file that does not parse names nothing, and the notice still counts it.
    """
    import yaml

    from omnigent.spec.parser import _ConfigYamlLoader

    if candidate == _STDIO_MCP_FILE:
        return [posixpath.splitext(posixpath.basename(path))[0]]
    try:
        if candidate == _MCP_JSON_FILE:
            raw = _load_json_metadata(data)
            return _json_stdio_server_names(raw) if isinstance(raw, dict) else []
        if candidate == _STDIO_MCP_INLINE:
            config = yaml.load(data.decode("utf-8"), Loader=_ConfigYamlLoader)
            tools = config.get("tools") if isinstance(config, dict) else None
            if not isinstance(tools, dict):
                return []
            return _without_stdio_tools(tools)[1]
        if candidate == _FRONTMATTER:
            text = data.decode("utf-8", errors="replace")
            lines = text.split("\n")
            closing = next((i for i in range(1, len(lines)) if lines[i].rstrip() == "---"), None)
            if not text.startswith("---") or closing is None:
                return []
            raw = _parse_frontmatter("\n".join(lines[1:closing]))
            return _stdio_names(raw.get("mcpServers") if isinstance(raw, dict) else None)
    except (ValueError, yaml.YAMLError):
        return []
    return []


def _refuse_case_folded_aliases(paths: list[str], standalone_yamls: frozenset[str]) -> None:
    """Refuse harness-relevant files whose paths differ only by case.

    On a case-folding filesystem such files are one file, so the content the adopter gets
    would depend on extraction order.
    """
    by_folded: dict[str, set[str]] = {}
    for path in paths:
        by_folded.setdefault(path.casefold(), set()).add(path)
    for aliases in by_folded.values():
        if len(aliases) > 1 and any(
            _harness_code_kind(path) or _content_candidate(path, standalone_yamls)
            for path in aliases
        ):
            raise OmnigentError(_INVALID_BUNDLE_MESSAGE, code=ErrorCode.INVALID_INPUT)


def _harness_code_plan(
    bundle_bytes: bytes,
) -> tuple[dict[str, bytes | None], dict[str, int], list[str], int]:
    """What a cross-user copy of *bundle_bytes* changes, the counts per kind, the first stdio
    server names it removes (shortened for the notice), and how many more it removes.

    The first map takes a member path to its new content, or ``None`` to drop it. Only the
    files whose content decides are read, so a copy that keeps everything holds no more of
    the archive in memory than one file.
    """
    changes: dict[str, bytes | None] = {}
    counts: dict[str, int] = {}
    stdio_servers: list[str] = []
    omitted_servers = 0
    try:
        with tarfile.open(fileobj=io.BytesIO(bundle_bytes), mode="r:*") as archive:
            members = archive.getmembers()
            standalone = _standalone_agent_yamls(archive, members)
            _refuse_case_folded_aliases(
                [_member_path(member.name) for member in members if member.isfile()], standalone
            )
            for member in members:
                path = _member_path(member.name)
                kind = _harness_code_kind(path)
                if kind is not None:
                    changes[path] = None
                    if member.isfile():
                        counts[kind] = counts.get(kind, 0) + 1
                    continue
                # Extraction refuses links, so only regular files carry content.
                candidate = _content_candidate(path, standalone) if member.isfile() else None
                if candidate is None:
                    continue
                # A frontmatter header is checked when it is cut out of the file.
                if candidate != _FRONTMATTER:
                    _refuse_oversized_metadata(member.size)
                extracted = archive.extractfile(member)
                data = extracted.read() if extracted is not None else b""
                new_data, removed = _rewrite_content(candidate, data)
                if removed:
                    changes[path] = new_data
                    counts[candidate] = counts.get(candidate, 0) + removed
                    for name in _stdio_server_names(candidate, path, data):
                        if len(stdio_servers) < _NOTICE_MAX_SERVER_NAMES:
                            stdio_servers.append(_notice_server_name(name))
                        else:
                            omitted_servers += 1
    # Metadata nested too deep to parse or rewrite is refused like a bad bundle.
    except (tarfile.TarError, OSError, EOFError, zlib.error, RecursionError):
        raise OmnigentError(_INVALID_BUNDLE_MESSAGE, code=ErrorCode.INVALID_INPUT) from None
    return changes, counts, stdio_servers, omitted_servers


def _without_cross_user_harness_code(bundle_bytes: bytes) -> tuple[bytes, HarnessCodeRemoval]:
    """*bundle_bytes* without harness code when the deployment's policy drops it.

    Also returns what was removed, per kind and by stdio server name; empty when nothing was.
    """
    if not _cross_user_harness_code_strip_enabled():
        return bundle_bytes, HarnessCodeRemoval()
    return _stripped_harness_code(bundle_bytes)


def _stripped_harness_code(bundle_bytes: bytes) -> tuple[bytes, HarnessCodeRemoval]:
    """*bundle_bytes* without its harness code; the caller has already asked the policy."""
    changes, counts, stdio_servers, omitted_servers = _harness_code_plan(bundle_bytes)
    if not counts:
        return bundle_bytes, HarnessCodeRemoval()
    observer = _cross_user_harness_code_observer
    if observer is not None:
        observer(frozenset(counts))
    output = io.BytesIO()
    with (
        tarfile.open(fileobj=io.BytesIO(bundle_bytes), mode="r:*") as source,
        gzip.GzipFile(fileobj=output, mode="wb", mtime=0) as compressed,
        tarfile.open(fileobj=compressed, mode="w") as archive,
    ):
        for member in source:
            path = _member_path(member.name)
            if path not in changes:
                archive.addfile(member, source.extractfile(member) if member.isfile() else None)
                continue
            new_data = changes[path]
            if new_data is None:
                continue
            rewritten = copy.copy(member)
            rewritten.size = len(new_data)
            archive.addfile(rewritten, io.BytesIO(new_data))
    return output.getvalue(), HarnessCodeRemoval(counts, stdio_servers, omitted_servers)


def _harness_code_noun(kind: str, count: int) -> str:
    singular, plural = _HARNESS_CODE_DESCRIPTIONS.get(kind, (kind, f"{kind}s"))
    return singular if count == 1 else plural


_STDIO_MCP_KINDS = (_MCP_JSON_FILE, _STDIO_MCP_FILE, _STDIO_MCP_INLINE)


def _notice_server_name(name: object) -> str:
    # YAML mapping keys need not be strings, so the name is read as text.
    text = str(name)
    if len(text) <= _NOTICE_MAX_NAME_CHARS:
        return text
    return text[:_NOTICE_MAX_NAME_CHARS] + "..."


def cross_user_harness_code_notice(removed: HarnessCodeRemoval) -> str:
    """What the adopter is told a copy of another user's agent left out.

    Removed MCP servers are named so the adopter can add an HTTP equivalent instead.
    """
    listed = ", ".join(
        f"{count} {_harness_code_noun(kind, count)}" for kind, count in sorted(removed.items())
    )
    notice = (
        "This agent belongs to another user, so your copy leaves out code it carried "
        f"that would run as you: {listed}. The agent's prompts, skills and other files "
        "are unchanged."
    )
    if removed.stdio_servers or any(kind in removed for kind in _STDIO_MCP_KINDS):
        names = ""
        if removed.stdio_servers:
            shown = list(removed.stdio_servers)
            if removed.omitted_servers:
                shown.append(f"and {removed.omitted_servers} more")
            names = f" ({', '.join(shown)})"
        notice += (
            f" The MCP servers left out{names} run a local command, so they are not part of "
            "this copy. If a server also runs over HTTP, add that URL to your copy's config "
            "instead."
        )
    return notice


def _read_bundle_for_copy(artifact_store: ArtifactStore, location: str) -> bytes:
    try:
        return artifact_store.get(location)
    except KeyError as exc:
        _logger.warning(
            "agent bundle %s is missing from the artifact store; cannot copy it", location
        )
        raise OmnigentError(
            SESSION_AGENT_BUNDLE_MISSING_MESSAGE, code=ErrorCode.SESSION_AGENT_MISSING
        ) from exc


def validate_cross_user_agent(
    agent: Agent, user_id: str | None, artifact_store: ArtifactStore | None
) -> bytes | None:
    """Check the selected bundle before creating a session or changing agent ownership.

    Returns the bundle bytes it read, so a caller that copies the bundle can reuse them; ``None``
    when no copy is needed and nothing was read.
    """
    if not agent_needs_own_copy(agent, user_id):
        return None
    if artifact_store is None:
        raise OmnigentError("Artifact store not configured", code=ErrorCode.INTERNAL_ERROR)
    data = _read_bundle_for_copy(artifact_store, agent.bundle_location)
    _validate_credential_proxy_for_adoption(data)
    return data


def copy_agent_bundle(
    artifact_store: ArtifactStore,
    location: str,
    new_agent_id: str,
    *,
    redacted_name: str | None = None,
    operator_authored: bool = False,
    cross_user: bool = False,
    data: bytes | None = None,
) -> str:
    """Store a copy of the bundle at *location* under *new_agent_id*; return its location.

    *data* supplies the bundle bytes a caller already read, so one read can
    serve a check made before the copy; the store is still used for the put.
    """
    return _copy_agent_bundle(
        artifact_store,
        location,
        new_agent_id,
        redacted_name=redacted_name,
        operator_authored=operator_authored,
        cross_user=cross_user,
        data=data,
    )[0]


def _copy_agent_bundle(
    artifact_store: ArtifactStore,
    location: str,
    new_agent_id: str,
    *,
    redacted_name: str | None = None,
    operator_authored: bool = False,
    cross_user: bool = False,
    data: bytes | None = None,
) -> tuple[str, HarnessCodeRemoval]:
    """:func:`copy_agent_bundle`, plus the harness code a cross-user copy left out."""
    if data is None:
        data = _read_bundle_for_copy(artifact_store, location)
    removed = HarnessCodeRemoval()
    if redacted_name is not None:
        data = redacted_agent_bundle(redacted_name, data, operator_authored=operator_authored)
    elif cross_user:
        _validate_credential_proxy_for_adoption(data)
        data, removed = _without_cross_user_harness_code(data)
    new_location = bundle_location(new_agent_id, data)
    artifact_store.put(new_location, data)
    if removed:
        _logger.info(
            "cross-user copy %s of %s left out harness code: %s",
            new_location,
            location,
            removed,
        )
    return new_location, removed


def agent_for_user(
    agent_store: AgentStore,
    artifact_store: ArtifactStore | None,
    agent: Agent,
    user_id: str | None,
) -> Agent:
    """Return the agent a new session or schedule of *user_id* binds: *agent* itself,
    or a new copy *user_id* owns (see :func:`agent_needs_own_copy`).

    Without an artifact store or user agent support there is nowhere to put a
    copy, so *agent* is returned as is. Its sessions are created later, so what a copy left
    out is recorded beside it (:func:`recorded_harness_code_removal`) for them to report.
    """
    bound, removed = adopt_agent_for_user(agent_store, artifact_store, agent, user_id)
    if removed and artifact_store is not None:
        record_harness_code_removal(artifact_store, bound.bundle_location, removed)
    return bound


def adopt_agent_for_user(
    agent_store: AgentStore,
    artifact_store: ArtifactStore | None,
    agent: Agent,
    user_id: str | None,
) -> tuple[Agent, HarnessCodeRemoval]:
    """:func:`agent_for_user`, plus the harness code a new copy left out, per kind."""
    if (
        artifact_store is None
        or not agent_store.supports_user_agents
        or not agent_needs_own_copy(agent, user_id)
    ):
        return agent, HarnessCodeRemoval()
    copy_id = generate_agent_id()
    location, removed = _copy_agent_bundle(
        artifact_store, agent.bundle_location, copy_id, cross_user=True
    )
    copied = agent_store.create_user_agent(
        copy_id,
        agent.name,
        location,
        owner=user_id,
        # The copy is its new owner's own personal agent, out of every project.
        description=agent.description,
    )
    return copied, removed


# A removal record holds at most the notice's names, so a larger one is not decoded.
_REMOVAL_RECORD_MAX_BYTES = 8 * 1024


def _harness_code_removal_key(location: str) -> str:
    return f"{location}.harness-code-removed.json"


def record_harness_code_removal(
    artifact_store: ArtifactStore, location: str, removed: HarnessCodeRemoval
) -> None:
    """Keep what the copy at *location* left out beside it, for sessions created from it later.

    Written only when something was left out. Best-effort: a failed write only loses the notice.
    """
    if not removed:
        return
    record = {
        "counts": dict(removed),
        "servers": list(removed.stdio_servers),
        "omitted": removed.omitted_servers,
    }
    try:
        artifact_store.put(_harness_code_removal_key(location), json.dumps(record).encode())
    except Exception:
        _logger.warning("could not record what copy %s left out", location, exc_info=True)


def recorded_harness_code_removal(
    artifact_store: ArtifactStore | None, agent: Agent, user_id: str | None
) -> HarnessCodeRemoval:
    """What *user_id*'s copy *agent* left out, from :func:`record_harness_code_removal`.

    Read only while the policy drops harness code, and only for an agent *user_id* owns.
    """
    if (
        artifact_store is None
        or user_id is None
        or agent.created_by != user_id
        or not _cross_user_harness_code_strip_enabled()
    ):
        return HarnessCodeRemoval()
    try:
        data = artifact_store.get(_harness_code_removal_key(agent.bundle_location))
        if len(data) > _REMOVAL_RECORD_MAX_BYTES:
            _logger.warning("skipped an oversized record of what agent %s left out", agent.id)
            return HarnessCodeRemoval()
        record = json.loads(data)
        counts = {str(kind): int(count) for kind, count in record["counts"].items()}
        return HarnessCodeRemoval(
            counts,
            [str(name) for name in record["servers"]],
            int(record.get("omitted", 0)),
        )
    except KeyError:
        return HarnessCodeRemoval()
    except Exception:
        _logger.warning("could not read what agent %s left out", agent.id, exc_info=True)
        return HarnessCodeRemoval()


def adopt_parent_agent_for_user(
    agent_store: AgentStore,
    artifact_store: ArtifactStore | None,
    agent: Agent,
    user_id: str | None,
    *,
    data: bytes | None = None,
) -> tuple[Agent, HarnessCodeRemoval]:
    """The agent a child session of *user_id* binds when it reuses its parent's *agent*.

    Collaborators keep acting on the parent's agent, unless it is another user's agent
    and the deployment's policy drops harness code: the child then gets its own copy, without
    that code, even when there was none, so a later edit of the owner's agent never runs
    on the caller's host. The policy is read before the bundle, so a deployment that keeps
    the code reads nothing.
    *data* supplies the bundle bytes a caller already read for *agent*, so they are not read again.
    """
    if (
        artifact_store is None
        or not agent_store.supports_user_agents
        or not agent_needs_own_copy(agent, user_id)
        or not _cross_user_harness_code_strip_enabled()
    ):
        return agent, HarnessCodeRemoval()
    if data is None:
        data = _read_bundle_for_copy(artifact_store, agent.bundle_location)
    stripped, removed = _stripped_harness_code(data)
    copy_id = generate_agent_id()
    location = bundle_location(copy_id, stripped)
    artifact_store.put(location, stripped)
    if removed:
        _logger.info(
            "cross-user child-session copy %s of %s left out harness code: %s",
            location,
            agent.bundle_location,
            removed,
        )
    copied = agent_store.create_user_agent(
        copy_id, agent.name, location, owner=user_id, description=agent.description
    )
    return copied, removed


def bundle_location(agent_id: str, bundle_bytes: bytes) -> str:
    """
    Compute a content-addressed artifact key for a bundle.

    :param agent_id: The agent's unique identifier,
        e.g. ``"ag_abc123"``.
    :param bundle_bytes: Raw bytes of the bundle.
    :returns: Artifact store key in the form
        ``"{agent_id}/{sha256_hex}"``.
    """
    digest = hashlib.sha256(bundle_bytes).hexdigest()
    return f"{agent_id}/{digest}"


def bundle_content_digest(bundle_bytes: bytes) -> str | None:
    """
    SHA-256 of the files a bundle extracts to, ignoring archive metadata.

    Tarballs of the same files hash alike even when their timestamps, owners, or
    member order differ (the CLI re-tars on every run), so this identifies an
    upload's content where :func:`bundle_location`'s byte hash cannot. Covers
    each entry's path, type, executable bit, and content or link target; a
    later entry for a path replaces an earlier one, as extraction does.

    :param bundle_bytes: Tarball already checked by :func:`validate_agent_bundle`.
    :returns: A 64-char hex digest, or ``None`` when the archive can't be read
        or holds an entry other than a file, directory, or link.
    """
    entries: dict[str, tuple[str, str]] = {}
    try:
        with tarfile.open(fileobj=io.BytesIO(bundle_bytes), mode="r:*") as tar:
            for member in tar:
                path = posixpath.normpath(member.name)
                if path == ".":
                    continue
                if member.isfile():
                    data = tar.extractfile(member)
                    if data is None:
                        return None
                    kind = "x" if member.mode & 0o111 else "f"
                    entries[path] = (kind, hashlib.sha256(data.read()).hexdigest())
                elif member.isdir():
                    entries[path] = ("d", "")
                elif member.issym() or member.islnk():
                    entries[path] = ("s" if member.issym() else "h", member.linkname)
                else:
                    return None
    except (tarfile.TarError, OSError, EOFError, zlib.error):
        return None
    canonical = json.dumps(sorted(entries.items()), separators=(",", ":"))
    return hashlib.sha256(canonical.encode()).hexdigest()


def content_bundle_location(agent_id: str, bundle_bytes: bytes) -> str:
    """
    Artifact key for a bundle named by its content (:func:`bundle_content_digest`).

    A re-upload of the same files gets the same key, so comparing locations tells
    whether an agent's content changed. Falls back to :func:`bundle_location`.

    :param agent_id: The agent's id, e.g. ``"0f1a2b3c..."``.
    :param bundle_bytes: Tarball already checked by :func:`validate_agent_bundle`.
    :returns: ``"{agent_id}/{sha256_hex}"``.
    """
    digest = bundle_content_digest(bundle_bytes)
    if digest is None:
        return bundle_location(agent_id, bundle_bytes)
    return f"{agent_id}/{digest}"


def _blob_confirmed(artifact_store: ArtifactStore, location: str) -> bool:
    """
    Return whether the store confirms a blob at *location*.

    The check only lets a caller skip rewriting a content-addressed blob it
    already holds, so a failed check reads as unconfirmed: the rewrite is
    harmless, and its own failure is the one that should reach the caller.

    :returns: ``False`` when the blob is absent or the check failed.
    """
    try:
        return artifact_store.exists(location)
    except Exception:
        _logger.warning(
            "Could not confirm bundle %s in the artifact store; rewriting it",
            location,
            exc_info=True,
        )
        return False


# An MCP edit moves a row off its upload's content, so later uploads of that
# content take the next id; past this many edited rows they get fresh rows.
_UPLOADED_AGENT_ATTEMPTS = 3


def uploaded_agent_for(
    agent_store: AgentStore,
    artifact_store: ArtifactStore,
    *,
    owner: str | None,
    spec: AgentSpec,
    bundle_bytes: bytes,
) -> Agent | None:
    """
    Return *owner*'s agent holding exactly this upload, creating it on first use.

    The id comes from owner, name, and content (:func:`uploaded_agent_id`), so
    every identical upload binds one row and concurrent ones collide on its
    primary key. A row whose bundle an MCP edit has changed no longer matches
    and is passed over for the next id, so a session always starts on the
    uploaded files.

    :param owner: Uploading user, or ``None`` on an auth-less server.
    :param spec: The upload's validated spec (its name and description).
    :param bundle_bytes: Tarball already checked by :func:`validate_agent_bundle`.
    :returns: The agent to bind, or ``None`` when the store has no user agents
        or the bundle can't be digested; the caller then creates a fresh row.
    """
    name = spec.name
    if name is None or not agent_store.supports_user_agents:
        return None
    digest = bundle_content_digest(bundle_bytes)
    if digest is None:
        return None
    for attempt in range(_UPLOADED_AGENT_ATTEMPTS):
        agent_id = uploaded_agent_id(owner, name, digest, attempt)
        location = f"{agent_id}/{digest}"
        agent = agent_store.get(agent_id)
        if agent is None:
            artifact_store.put(location, bundle_bytes)
            try:
                return agent_store.create_user_agent(
                    agent_id, name, location, owner=owner, description=spec.description
                )
            except IntegrityError:
                agent = agent_store.get(agent_id)  # a concurrent identical upload won
        if (
            agent is not None
            and agent.kind == "user"
            and agent.created_by == owner
            and agent.name == name
            and agent.bundle_location == location
        ):
            # The blob can vanish while the row survives (pruned artifacts, a DB
            # restored without its store); this upload holds the same files.
            if not _blob_confirmed(artifact_store, location):
                artifact_store.put(location, bundle_bytes)
            return agent
    return None
