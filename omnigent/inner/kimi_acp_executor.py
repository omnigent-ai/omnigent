"""Governed headless Kimi turns over ``kimi acp``.

``kimi -p`` auto-approves every native tool, so the policy engine never sees a
call before it runs. Over ACP, Kimi asks the client with
``session/request_permission`` and runs a tool only after an explicit allow;
a rejection, a cancellation, a failed reply, or a closed connection leaves the
tool un-run. :class:`KimiAcpExecutor` drives that path and routes every request
through the TOOL_CALL policy and approval cards of :class:`AcpExecutor`.

Kimi's own permission layer approves many tools without asking
(reads, searches, web fetches, sub-agents, writes inside a git checkout,
read-only shell commands), and its config can set an approval mode. Each process
therefore starts against a fresh private ``KIMI_CODE_HOME`` whose ``config.toml`` keeps only
the model and provider settings from the user's config and adds:

- an ``ask`` rule for every tool, which Kimi evaluates before its own
  allowlists, project rules, and yolo mode;
- ``default_permission_mode = "manual"``, re-pinned with ``session/set_mode``
  before every prompt, because Kimi's auto mode approves ahead of all rules;
- no hooks, MCP servers, experimental features, or trust overrides.

Kimi re-reads its home when a session is created, so under bwrap and seatbelt
the entries it reloads (config, MCP servers, trust records, plugins, ``bin/``)
are read-only, and a process whose session was reset is restarted rather than asked
for a new session. Kimi still writes the rest of its home, including the plan
files plan mode keeps under ``sessions/``. The user's auth directories are
shared writable so token refreshes persist, which also lets an allowed tool
change them. A binary under the user's Kimi home (the default install) or a
sandbox write root runs from a hash-pinned copy, which also keeps Kimi from
applying an update staged beside it. The process is killed when it reports a
mode other than the pinned one or prints anything but JSON-RPC.

Kimi runs its tools itself, so its model reads each output before Omnigent
receives it. Every output is checked against ``PHASE_TOOL_RESULT`` before it
reaches the transcript or the user; a blocked or rewritten result also stops
the process, so nothing derived from the original is surfaced and the next turn
starts from the policy-checked transcript. Kimi Code 2.6.0 is the first
release whose ``ask`` rule covers the tools Kimi approves by default; older
versions are refused at handshake.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import os
import re
import shutil
import socket
import stat
import tempfile
import tomllib
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import tomlkit

from omnigent.harnesses.kimi_native.credentials import resolve_user_kimi_home
from omnigent.inner import _proc
from omnigent.inner.acp_executor import (
    AcpAgentConfig,
    AcpExecutor,
    _canonicalize_tool_args,
    _resolve_policy_cwd,
)
from omnigent.inner.agent_env import clean_agent_env, declared_passthrough
from omnigent.inner.datamodel import OSEnvSandboxSpec, OSEnvSpec
from omnigent.inner.executor import (
    ExecutorConfig,
    ExecutorError,
    ExecutorEvent,
    Message,
    ToolCallComplete,
    ToolCallStatus,
    ToolSpec,
    TurnComplete,
)

from .sandbox import (
    create_exec_launcher,
    harness_sandbox_preparation,
    pin_session_workspace,
    resolve_sandbox,
    validate_harness_sandbox,
    with_additional_read_roots,
    with_additional_write_roots,
    with_read_only_paths,
    with_spawn_env_allowlist,
)

_logger = logging.getLogger(__name__)

MIN_KIMI_ACP_VERSION = (2, 6, 0)

# Mirrors Kimi's ACP ``inferToolKind``: the kind it announces for each tool.
_KIMI_TOOL_KINDS: dict[str, str] = {
    "Read": "read",
    "Glob": "read",
    "Grep": "read",
    "Write": "edit",
    "Edit": "edit",
    "Bash": "execute",
    "Terminal": "execute",
    "WebFetch": "fetch",
    "WebSearch": "fetch",
    "Think": "think",
}
# Policy identities. Kimi's searches read files anywhere, including ``~``.
_KIMI_CANONICAL_TOOLS: dict[str, str] = {
    "Bash": "sys_os_shell",
    "Write": "sys_os_edit",
    "Edit": "sys_os_edit",
    "Read": "sys_os_read",
    "ReadMediaFile": "sys_os_read",
    "Grep": "sys_os_read",
    "Glob": "sys_os_read",
    "FetchURL": "web_fetch",
    "WebFetch": "web_fetch",
    "WebSearch": "web_search",
}
_KIMI_SEARCH_TOOLS = frozenset({"Grep", "Glob"})
# Sub-agents ask through the same connection but never announce their calls,
# so their requests cannot be bound to the arguments that will run.
_KIMI_UNBOUND_TOOLS = frozenset({"Agent", "AgentSwarm"})
# Tools Kimi approves without asking by default. A policy still sees each one,
# but when no policy objects they run without an approval card, as in Kimi;
# file reads only inside the working directory. Goal tools are left out: their
# start review reuses the approval options.
_KIMI_DEFAULT_APPROVED_TOOLS = frozenset(
    {
        "Read",
        "Grep",
        "Glob",
        "ReadMediaFile",
        "SetTodoList",
        "TodoList",
        "TaskList",
        "TaskOutput",
        "WaitFor",
        "CronList",
        "AskUserQuestion",
        "NotifyUser",
        "Skill",
        "ExitPlanMode",
        "GetGoal",
        "select_tools",
    }
)
# Identities approved without a card; a title that resolves elsewhere still asks.
_KIMI_SILENT_IDENTITIES = (_KIMI_DEFAULT_APPROVED_TOOLS - set(_KIMI_CANONICAL_TOOLS)) | {
    "sys_os_read"
}
_GLOB_ESCAPES = ("{", "..", "~")
# Kimi's options for a tool approval. Questions and plan reviews offer others.
_KIMI_APPROVAL_OPTION_IDS = frozenset({"approve_once", "approve_always", "reject"})
_CONFIG_KEYS_KEPT = (
    "providers",
    "models",
    "default_model",
    "default_provider",
    "thinking",
    "model_catalog",
)
_AUTH_ENTRIES = ("credentials", "oauth")
# Home entries Kimi reloads that the sandboxed process must not change. Kimi
# writes the rest of its home (sessions, indexes, logs) with temp-file renames,
# so the home itself stays writable.
_READ_ONLY_FILES = {"config.toml": None, "mcp.json": '{"mcpServers": {}}\n'}
_READ_ONLY_DIRS = ("bin", "plugins", "workspace-trust")
_VERSION_RE = re.compile(r"^(\d+)\.(\d+)\.(\d+)")
_STREAM_LIMIT = 16 * 1024 * 1024
# Adapter bridges a delegating executor forwards to this one.
GOVERNED_BRIDGE_ATTRS = (
    "_policy_evaluator",
    "_elicitation_handler",
    "_elicitation_choice_handler",
)


@dataclass
class _AnnouncedCall:
    """What Kimi announced for one tool call before asking about it."""

    kind: str | None
    args: dict[str, Any] | None
    # The tool name, when the announcement carried it (a streamed call's first
    # update); otherwise the title is a model-written description.
    name: str | None = None
    conflicted: bool = False


def _reject_constant(value: str) -> None:
    raise ValueError(f"non-standard JSON constant {value}")


def _announced_args(update: dict[str, Any]) -> dict[str, Any] | None:
    """Arguments from a Kimi tool announcement, or ``None`` when not a complete object.

    Kimi streams the arguments text as the last text block of ``content`` and
    sends ``rawInput`` only once the call starts, which is after approval.
    """
    raw = update.get("rawInput")
    if isinstance(raw, dict):
        return raw
    content = update.get("content")
    if not isinstance(content, list):
        return None
    texts = [
        block["content"]["text"]
        for block in content
        if isinstance(block, dict)
        and block.get("type") == "content"
        and isinstance(block.get("content"), dict)
        and block["content"].get("type") == "text"
        and isinstance(block["content"].get("text"), str)
    ]
    if not texts:
        return None
    try:
        parsed = json.loads(texts[-1], parse_constant=_reject_constant)
    except ValueError:
        return None
    return parsed if isinstance(parsed, dict) else None


def _parse_version(raw: object) -> tuple[int, int, int] | None:
    match = _VERSION_RE.match(raw) if isinstance(raw, str) else None
    return (int(match[1]), int(match[2]), int(match[3])) if match else None


def _is_within(path: Path, root: Path) -> bool:
    return path == root or root in path.parents


def build_governed_kimi_config(
    user_config_text: str | None, *, skills_dirs: Sequence[str] = ()
) -> str:
    """Render the private ``config.toml`` for a governed Kimi process.

    :param user_config_text: The user's ``config.toml``, or ``None`` when absent.
        Only model and provider settings are kept.
    :param skills_dirs: Extra skill directories to load.
    :returns: TOML text.
    """
    user = tomllib.loads(user_config_text) if user_config_text else {}
    config: dict[str, Any] = {key: user[key] for key in _CONFIG_KEYS_KEPT if key in user}
    config["default_permission_mode"] = "manual"
    config["watch"] = {"enabled": False}
    config["workspace"] = {"require_trust": True}
    if skills_dirs:
        config["extra_skill_dirs"] = list(skills_dirs)
    config["permission"] = {
        "rules": [
            {"decision": "ask", "scope": "user", "pattern": "*", "reason": "Omnigent tool policy"}
        ]
    }
    return tomlkit.dumps(config)


def _fail_closed_evaluator(
    evaluate: Callable[[str, dict[str, Any]], Awaitable[Any]],
) -> Callable[[str, dict[str, Any]], Awaitable[Any]]:
    """Deny when policy evaluation fails, so an outage never skips a policy."""

    async def wrapped(phase: str, data: dict[str, Any]) -> Any:
        try:
            return await evaluate(phase, data)
        except Exception as exc:  # noqa: BLE001 — any evaluation failure denies
            _logger.warning("kimi acp: policy evaluation failed; denying: %s", exc)
            return SimpleNamespace(action="POLICY_ACTION_DENY", reason="policy evaluation failed")

    return wrapped


def _user_auth_dirs(user_home: Path) -> list[Path]:
    """The user's Kimi auth directories, refusing anything but real, owned directories.

    They become sandbox write roots, so a symlink (for example to ``$HOME``)
    would hand the jail far more than tokens.
    """
    found = []
    for entry in _AUTH_ENTRIES:
        path = user_home / entry
        try:
            info = path.lstat()
        except FileNotFoundError:
            continue
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
            raise RuntimeError(
                f"Kimi auth entry {path} must be a directory owned by the current user"
            )
        found.append(path)
    return found


def _sha256_copy(source: int, dest: int | None) -> str:
    digest = hashlib.sha256()
    while chunk := os.read(source, 1 << 20):
        digest.update(chunk)
        if dest is not None:
            os.write(dest, chunk)
    return digest.hexdigest()


def _pin_binary(source: Path, exposed: Sequence[Path]) -> Path:
    """Copy *source* to ``~/.cache/omnigent/kimi/<sha256>/kimi`` and return the copy.

    The bytes are hashed as they are copied and the copy is hashed again, so
    what runs is exactly what was hashed. A script launcher is refused: its
    interpreter would still load a payload from the writable location.
    """
    root = Path.home() / ".cache" / "omnigent" / "kimi"
    if any(_is_within(root.resolve(strict=False), path) for path in exposed):
        raise RuntimeError(f"cannot pin the Kimi binary: {root} is writable by Kimi sessions")
    fd = os.open(source, os.O_RDONLY | os.O_NOFOLLOW)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or os.pread(fd, 2, 0) == b"#!":
            raise RuntimeError(
                f"governed Kimi sessions cannot pin {source}, a script under a directory "
                "Kimi sessions write; "
                "install Kimi Code elsewhere and set OMNIGENT_KIMI_PATH"
            )
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        staging = Path(tempfile.mkdtemp(prefix=".pin-", dir=root))
        try:
            copy = staging / "kimi"
            out = os.open(copy, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o500)
            try:
                digest = _sha256_copy(fd, out)
            finally:
                os.close(out)
            target = root / digest
            if not target.is_dir():
                with contextlib.suppress(OSError):
                    staging.rename(target)
        finally:
            shutil.rmtree(staging, ignore_errors=True)
    finally:
        os.close(fd)
    pinned = target / "kimi"
    info = os.lstat(target)
    if (
        stat.S_ISLNK(info.st_mode)
        or info.st_uid != os.getuid()
        or stat.S_IMODE(info.st_mode) & 0o077
    ):
        raise RuntimeError(f"cannot pin the Kimi binary: {target} is not a private directory")
    check = os.open(pinned, os.O_RDONLY | os.O_NOFOLLOW)
    try:
        if _sha256_copy(check, None) != digest:
            raise RuntimeError(f"cannot pin the Kimi binary: {pinned} does not match {source}")
    finally:
        os.close(check)
    return pinned


def _first_bytes(path: Path, count: int = 256) -> bytes:
    try:
        with path.open("rb") as handle:
            return handle.read(count)
    except OSError:
        return b""


def _node_script(path: Path) -> bool:
    line = _first_bytes(path).split(b"\n", 1)[0]
    return line.startswith(b"#!") and b"node" in line.split(b"/")[-1]


class _GuardedStdout:
    """Kimi's stdout reader; anything but a JSON object trips the executor."""

    def __init__(self, reader: asyncio.StreamReader, trip: Callable[[str], None]) -> None:
        self._reader = reader
        self._trip = trip

    async def readline(self) -> bytes:
        try:
            line = await self._reader.readline()
        except OSError:
            return b""
        except ValueError:
            # A line past the stream limit is not JSON-RPC either.
            self._trip("Kimi printed a line past the stream limit")
            return b""
        if line.strip():
            try:
                valid = isinstance(json.loads(line), dict)
            except ValueError:
                valid = False
            if not valid:
                self._trip("Kimi printed output that is not JSON-RPC")
                return b""
        return line


class KimiAcpExecutor(AcpExecutor):
    """Drive ``kimi acp`` with every tool call routed through Omnigent policy."""

    def __init__(
        self,
        *,
        binary_path: str,
        cwd: str | None = None,
        os_env: OSEnvSpec | None = None,
        model: str | None = None,
        plan: bool = False,
        skills_dirs: Sequence[str] = (),
    ) -> None:
        self._kimi_calls: dict[str, _AnnouncedCall] = {}
        self._kimi_home: Path | None = None
        self._kimi_auth_dirs: list[Path] = []
        self._auto_allow_request = False
        self._kimi_mode = "plan" if plan else "default"
        self._kimi_skills_dirs = tuple(skills_dirs)
        self._had_session = False
        self._tripped: str | None = None
        # Policy identity of each call this executor approved, for its result check.
        self._kimi_approved: dict[str, tuple[str, dict[str, Any]]] = {}
        super().__init__(
            AcpAgentConfig(
                command=f"{binary_path} acp",
                name="Kimi",
                model=model,
                omnigent_mcp=False,
                inject_system_prompt=False,
            ),
            cwd=cwd,
            os_env=os_env,
        )
        # Keep the binary path verbatim; ``command`` is only split for display.
        self._argv = [binary_path, "acp"]
        # Kimi's own file I/O stays inside its sandbox instead of being served
        # on the host without a matching permission request.
        self._fs_delegation = False

    # -- policy bridges ------------------------------------------------------

    @property
    def _bypass_permissions(self) -> bool:
        return self._auto_allow_request or super()._bypass_permissions

    # -- process -------------------------------------------------------------

    def _trip(self, reason: str) -> None:
        """Stop a Kimi process that left the pinned protocol state."""
        if self._tripped is None:
            _logger.error("kimi acp: stopping the Kimi process: %s", reason)
            self._tripped = reason
        _proc.kill_tree(self._proc)

    def _source(self) -> Path:
        return Path(shutil.which(self._argv[0]) or self._argv[0]).resolve(strict=False)

    def _launch(self, write_roots: Sequence[Path] = ()) -> tuple[str, list[str], list[Path]]:
        """``(executable, args, read roots)``.

        Never runs a file Kimi or a jailed tool can rewrite.

        The default install lives in the user's Kimi home, which Kimi sessions
        write, so a binary there or under a sandbox write root runs from a
        hash-pinned copy. A Node script runs under ``node --disable-sigusr1``,
        so the flag never reaches the tools Kimi starts.
        """
        exposed = [
            resolve_user_kimi_home().resolve(strict=False),
            *(r.resolve(strict=False) for r in write_roots),
        ]

        def safe(path: Path) -> Path:
            return (
                _pin_binary(path, exposed)
                if any(_is_within(path, root) for root in exposed)
                else path
            )

        source = safe(self._source())
        if _node_script(source):
            found = shutil.which("node")
            if found is None:
                raise RuntimeError(
                    "governed Kimi sessions need node on PATH to run the Kimi script"
                )
            node = safe(Path(found).resolve())
            package = next((p for p in source.parents if p.name == "node_modules"), source.parent)
            return (
                str(node),
                ["--disable-sigusr1", str(source), *self._argv[1:]],
                [node.parent, package],
            )
        return str(source), self._argv[1:], [source.parent]

    def _prepare_home(self) -> Path:
        """Create a fresh private Kimi home; only auth directories are shared."""
        self._remove_home()
        home = Path(tempfile.mkdtemp(prefix="omnigent-kimi-acp-"))
        self._kimi_home = home
        user_home = resolve_user_kimi_home()
        user_config = user_home / "config.toml"
        text = user_config.read_text(encoding="utf-8") if user_config.is_file() else None
        config = build_governed_kimi_config(text, skills_dirs=self._kimi_skills_dirs)
        files = {**_READ_ONLY_FILES, "config.toml": config}
        for name, content in files.items():
            fd = os.open(home / name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(content or "")
        for name in _READ_ONLY_DIRS:
            (home / name).mkdir(mode=0o700)
        self._kimi_auth_dirs = _user_auth_dirs(user_home)
        for source in self._kimi_auth_dirs:
            (home / source.name).symlink_to(source, target_is_directory=True)
        return home

    def _remove_home(self) -> None:
        home, self._kimi_home = self._kimi_home, None
        if home is not None:
            shutil.rmtree(home, ignore_errors=True)

    async def _start_process(self) -> None:
        """Start ``kimi acp`` over a socket pair rather than pipes.

        A pipe can be reopened through ``/proc/<pid>/fd`` by any process of the
        same user, which would let a tool write to or read from
        Kimi's channel; a socket cannot be reopened that way.
        """
        _resolve_policy_cwd(self._cwd, self._os_env, session_id=self._session_id)
        # Relative paths also require an available inherited process directory.
        if not os.path.isabs(self._cwd):
            _resolve_policy_cwd(None, self._os_env, session_id=self._session_id)
        self._kimi_calls.clear()
        # A new process has no session; a stale id would wedge every later turn.
        self._reset_session_state()
        self._had_session = False
        self._tripped = None
        self._initialized = False
        self._image_supported = False
        self._authenticated = False
        self._auth_advertisement = {}
        self._prepare_home()
        env = self._build_spawn_env()
        launch_path, argv = self._sandbox_launch(tuple(env.keys()))
        parent, child = socket.socketpair()
        try:
            process = await asyncio.create_subprocess_exec(
                launch_path,
                *argv,
                stdin=child.fileno(),
                stdout=child.fileno(),
                stderr=asyncio.subprocess.PIPE,
                env=env,
                cwd=self._cwd,
                limit=_STREAM_LIMIT,
                **_proc.spawn_kwargs(),
            )
        except BaseException:
            parent.close()
            raise
        finally:
            child.close()
        reader, writer = await asyncio.open_connection(sock=parent, limit=_STREAM_LIMIT)
        process.stdin = writer  # type: ignore[assignment]
        process.stdout = _GuardedStdout(reader, self._trip)  # type: ignore[assignment]
        self._proc = process
        self._reader_task = asyncio.create_task(self._read_stdout())
        self._stderr_task = asyncio.create_task(self._read_stderr())

    def _build_spawn_env(self) -> dict[str, str]:
        env = clean_agent_env(
            allow_prefixes=("KIMI_", "MOONSHOT_"),
            extra_allowed=declared_passthrough(self._os_env),
        )
        # KIMI_CODE_* variables switch on workspace trust, experiments, and
        # watching; the governed process sets only its own.
        for name in [name for name in env if name.startswith("KIMI_CODE_")]:
            del env[name]
        if self._kimi_home is not None:
            env["KIMI_CODE_HOME"] = str(self._kimi_home)
        env["KIMI_CODE_WATCH"] = "0"
        env["KIMI_CODE_NO_AUTO_UPDATE"] = "1"
        # Scheduled prompts would run outside any Omnigent turn.
        env["KIMI_DISABLE_CRON"] = "1"
        # SIGUSR1 would otherwise open Node's inspector to any same-user process.
        # A single-executable build takes Node flags only from the environment,
        # which its tools inherit; a script gets the flag on its command line.
        env.pop("NODE_OPTIONS", None)
        if not _first_bytes(self._source(), 2).startswith(b"#!"):
            env["NODE_OPTIONS"] = "--disable-sigusr1"
        # The single-executable build extracts native assets under the cache dir.
        if self._kimi_home is not None:
            env["XDG_CACHE_HOME"] = str(self._kimi_home / "cache")
        # The home's read-only ``bin/`` comes first on PATH, so no writable
        # entry shadows the ripgrep that _link_ripgrep puts there.
        if self._kimi_home is not None and shutil.which("rg") is not None:
            env["PATH"] = os.pathsep.join(
                p for p in (str(self._kimi_home / "bin"), env.get("PATH", "")) if p
            )
        return env

    def _link_ripgrep(self, write_roots: Sequence[Path]) -> Path | None:
        """Link the home's ``bin/rg`` to the ripgrep Kimi's searches run; return the linked file.

        A ripgrep that a sandbox write root holds runs from its hash-pinned copy,
        so a tool cannot swap the binary a silently approved search executes.
        """
        found = shutil.which("rg")
        if found is None or self._kimi_home is None:
            return None
        source = Path(found).resolve(strict=False)
        if not source.is_file():
            raise RuntimeError(
                f"governed Kimi sessions need ripgrep as a regular file, not {source}"
            )
        exposed = [
            self._kimi_home.resolve(strict=False),
            *(root.resolve(strict=False) for root in write_roots),
        ]
        if any(_is_within(source, root) for root in exposed):
            source = _pin_binary(source, exposed)
        link = self._kimi_home / "bin" / "rg"
        if not link.is_symlink():
            link.symlink_to(source)
        return source

    def _sandbox_launch(self, spawn_env_names: tuple[str, ...]) -> tuple[str, list[str]]:
        os_env = self._os_env
        if os_env is None:
            self._link_ripgrep(())
            return self._launch()[:2]
        with harness_sandbox_preparation():
            cwd = pin_session_workspace(os_env, Path(self._cwd or os.getcwd()))
            validate_harness_sandbox(os_env, "Kimi", cwd=cwd)
            if (os_env.sandbox or OSEnvSandboxSpec()).type == "none":
                self._link_ripgrep(())
                return self._launch()[:2]
            sandbox = resolve_sandbox(os_env, cwd)
            if not sandbox.active:
                raise OSError("Kimi requires an active sandbox for the requested policy")
            home = self._kimi_home
            assert home is not None
            sandbox = with_additional_write_roots(sandbox, [home, *self._kimi_auth_dirs])
            # Kimi downloads ripgrep into its home when none is on PATH.
            ripgrep = self._link_ripgrep(sandbox.write_roots)
            if ripgrep is None:
                raise RuntimeError("governed Kimi sessions need ripgrep (rg) on PATH")
            binary, rest, read_roots = self._launch(sandbox.write_roots)
            extra = [ripgrep.parent, *(Path(d) for d in self._kimi_skills_dirs)]
            sandbox = with_additional_read_roots(sandbox, [*read_roots, *extra])
            sandbox = with_read_only_paths(
                sandbox, [home / name for name in (*_READ_ONLY_FILES, *_READ_ONLY_DIRS)]
            )
            sandbox = with_spawn_env_allowlist(sandbox, spawn_env_names)
            return create_exec_launcher(binary, sandbox, cwd=str(cwd)), rest

    async def _ensure_initialized(self) -> None:
        await super()._ensure_initialized()
        info = self._auth_advertisement.get("agentInfo")
        version = _parse_version(info.get("version") if isinstance(info, dict) else None)
        if version is None or version < MIN_KIMI_ACP_VERSION:
            floor = ".".join(map(str, MIN_KIMI_ACP_VERSION))
            found = ".".join(map(str, version)) if version else "unknown"
            raise RuntimeError(
                f"Kimi Code {floor} or newer is required for governed sessions "
                f"(found {found}); upgrade with `kimi upgrade`."
            )

    async def _ensure_session(self) -> str:
        session_id = await super()._ensure_session()
        self._had_session = True
        # Auto mode approves ahead of every rule, and a resumed or configured
        # session may start in it, so pin the mode before every prompt.
        response = await self._rpc(
            "session/set_mode", {"sessionId": session_id, "modeId": self._kimi_mode}
        )
        if "error" in response:
            raise RuntimeError(
                f"Kimi rejected permission mode {self._kimi_mode!r}: {response['error']}"
            )
        return session_id

    async def run_turn(
        self,
        messages: list[Message],
        tools: list[ToolSpec],
        system_prompt: str,
        config: ExecutorConfig | None = None,
    ) -> AsyncIterator[ExecutorEvent]:
        # A new session re-reads the home, which this process's tools may have
        # written; start a fresh process with a fresh home instead.
        # A process whose output already ended is gone, even before it is reaped.
        ended = self._reader_task is not None and self._reader_task.done()
        if self._proc is not None and (
            self._tripped or ended or (self._session_id is None and self._had_session)
        ):
            await self.close()
        reported = False
        async for event in super().run_turn(messages, tools, system_prompt, config):
            if self._tripped is None and isinstance(event, ToolCallComplete):
                event = await self._check_result(event)
                yield event
                continue
            if self._tripped is not None:
                # Nothing Kimi produced after the stop reaches the transcript,
                # and a turn that was stopped never reports success.
                if isinstance(event, (ExecutorError, TurnComplete)) and not reported:
                    reported = True
                    yield ExecutorError(
                        message=f"kimi harness: {self._tripped}; the turn was stopped",
                        retryable=False,
                    )
                continue
            if isinstance(event, ExecutorError) and "updated by another client" in event.message:
                # Kimi will not reuse a session another writer touched; restart next turn.
                self._reset_session_state()
            yield event

    async def _check_result(self, event: ToolCallComplete) -> ToolCallComplete:
        """Evaluate PHASE_TOOL_RESULT on a Kimi tool's output before it is surfaced.

        Kimi's model has already read the output by now, so a blocked or
        rewritten result also stops the process: the next turn starts a fresh
        Kimi session from the transcript, which holds only what policy allowed.
        """
        evaluate = self._policy_evaluator
        call_id = event.metadata.get("call_id") if isinstance(event.metadata, dict) else None
        identity = self._kimi_approved.pop(call_id, None) if isinstance(call_id, str) else None
        if evaluate is None or (identity is None and event.status is not ToolCallStatus.SUCCESS):
            # A call that was not approved did not run and produced no output.
            return event
        name, arguments = identity or (event.name, {})
        verdict = await evaluate(
            "PHASE_TOOL_RESULT",
            {"result": event.result, "request_data": {"name": name, "arguments": arguments}},
        )
        action = getattr(verdict, "action", None)
        data = getattr(verdict, "data", None)
        if action in ("POLICY_ACTION_ALLOW", "POLICY_ACTION_UNSPECIFIED"):
            if data is None:
                return event
            self._trip("a tool result was rewritten by policy after Kimi had read it")
            return replace(
                event, result=data.get("result", data) if isinstance(data, dict) else data
            )
        reason = getattr(verdict, "reason", None)
        self._trip("a tool result was blocked by policy" + (f": {reason}" if reason else ""))
        return replace(
            event,
            status=ToolCallStatus.BLOCKED,
            result=None,
            error="Tool output withheld by policy.",
        )

    async def close(self) -> None:
        try:
            await super().close()
        finally:
            self._kimi_calls.clear()
            self._kimi_approved.clear()
            self._had_session = False
            self._remove_home()

    async def close_session(self, session_key: str) -> None:
        del session_key  # one Kimi process serves every session key
        await self.close()

    # -- tool identity -------------------------------------------------------

    def _check_mode(self, mode: object) -> None:
        if mode == self._kimi_mode:
            return
        if self._kimi_mode == "plan" and mode == "default":
            # Leaving plan mode needs the user's plan approval and keeps manual approvals.
            self._kimi_mode = "default"
            return
        self._trip(f"Kimi switched to mode {mode!r}")

    def _handle_session_update(self, update: dict[str, Any]) -> list[Any]:
        if update.get("sessionUpdate") == "current_mode_update":
            self._check_mode(update.get("currentModeId"))
        if update.get("sessionUpdate") == "config_option_update":
            for option in update.get("configOptions") or []:
                if isinstance(option, dict) and option.get("id") == "mode":
                    self._check_mode(option.get("currentValue"))
        self._note_announcement(update)
        return super()._handle_session_update(update)

    def _note_announcement(self, update: dict[str, Any]) -> None:
        call_id = update.get("toolCallId")
        if not isinstance(call_id, str) or not call_id:
            return
        update_type = update.get("sessionUpdate")
        kind = update.get("kind")
        if update_type == "tool_call":
            if call_id in self._kimi_calls:
                # One id, two calls: neither can be bound to its arguments.
                self._kimi_calls[call_id].conflicted = True
                return
            title = update.get("title")
            self._kimi_calls[call_id] = _AnnouncedCall(
                kind=kind if isinstance(kind, str) else None,
                args=_announced_args(update),
                name=title
                if update.get("status") == "pending" and isinstance(title, str)
                else None,
            )
            return
        call = self._kimi_calls.get(call_id)
        if update_type != "tool_call_update" or call is None:
            return
        if update.get("status") in ("completed", "failed"):
            del self._kimi_calls[call_id]
            return
        if isinstance(kind, str) and kind != call.kind:
            call.conflicted = True
        if "rawInput" in update or "content" in update:
            # The latest statement wins, and an incomplete one clears the
            # arguments, so a stale parse is never evaluated.
            call.args = _announced_args(update)

    def _extract_tool_call(self, params: dict[str, Any]) -> tuple[str, dict[str, Any]] | None:
        """Bind a permission request to the call Kimi announced, or fail closed."""
        tool_call = params.get("toolCall")
        if not isinstance(tool_call, dict):
            return None
        call_id = tool_call.get("toolCallId")
        title = tool_call.get("title")
        if not isinstance(call_id, str) or not isinstance(title, str) or not title:
            return None
        call = self._kimi_calls.get(call_id)
        if (
            title in _KIMI_UNBOUND_TOOLS
            or title.startswith("Tower")
            or call is None
            or call.conflicted
        ):
            return None
        # Kimi titles its requests with the tool name; it must match the kind
        # the call was announced with.
        kind = _KIMI_TOOL_KINDS.get(title, "other")
        if call.kind != kind or call.args is None or call.name not in (None, title):
            return None
        if kind in ("execute", "edit") and title not in _KIMI_CANONICAL_TOOLS:
            return None
        args = dict(call.args)
        if title in _KIMI_SEARCH_TOOLS:
            # A search root under another key would be unchecked, so it is
            # read as the path; two roots cannot be told apart, so refuse.
            if "directory" in args:
                if "path" in args:
                    return None
                args["path"] = args.pop("directory")
            # A search without a path covers the working directory; a glob
            # pattern can name its own targets.
            args.setdefault("path", ".")
            pattern = args.get("pattern")
            if (
                title == "Glob"
                and isinstance(pattern, str)
                and (pattern.startswith(("/", "~")) or ".." in pattern)
            ):
                args["paths"] = [pattern]
        name = self._bridge_tool_names.get(title) or _KIMI_CANONICAL_TOOLS.get(title) or title
        identity = _canonicalize_tool_args(name, args, {"kind": kind})
        if identity is None or identity[0] not in ("sys_os_edit", "sys_os_read"):
            return identity
        name, normalized = identity
        root = os.path.realpath(self._cwd)

        def relative(path: str) -> str:
            target = os.path.realpath(os.path.join(root, path))
            return (
                os.path.relpath(target, root)
                if os.path.commonpath((root, target)) == root
                else target
            )

        for key in ("path", "file_path", "notebook_path", "absolute_path"):
            if isinstance(normalized.get(key), str):
                normalized[key] = relative(normalized[key])
        normalized["paths"] = [relative(path) for path in normalized["paths"]]
        return name, normalized

    def _scoped_options(self, params: dict[str, Any]) -> list[tuple[str, dict[str, Any]]] | None:
        # "Approve for this session" makes Kimi approve later requests for the
        # same tool, which would hide those calls from policy.
        options = [o for o in self._permission_options(params) if o.get("kind") != "allow_always"]
        return super()._scoped_options({**params, "options": options})

    @staticmethod
    def _permission_outcome(
        params: dict[str, Any], *, allow: bool, option_id: str | None = None
    ) -> dict[str, Any]:
        options = [
            o for o in AcpExecutor._permission_options(params) if o.get("kind") != "allow_always"
        ]
        return AcpExecutor._permission_outcome(
            {**params, "options": options}, allow=allow, option_id=option_id
        )

    def _silent_ok(self, params: dict[str, Any]) -> bool:
        """Whether a call with no policy objection is approved without a card, as Kimi would."""
        tool_call = params.get("toolCall") if isinstance(params.get("toolCall"), dict) else {}
        option_ids = {o.get("optionId") for o in self._permission_options(params)}
        if (
            tool_call.get("title") not in _KIMI_DEFAULT_APPROVED_TOOLS
            or option_ids != _KIMI_APPROVAL_OPTION_IDS
        ):
            # Questions and plan reviews carry their own options and always reach the user.
            return False
        call_id = tool_call.get("toolCallId")
        call = self._kimi_calls.get(call_id) if isinstance(call_id, str) else None
        identity = self._extract_tool_call(params)
        # Only a call whose announcement named the tool is approved without a card.
        if (
            call is None
            or call.name is None
            or identity is None
            or identity[0] not in _KIMI_SILENT_IDENTITIES
        ):
            return False
        if identity[0] != "sys_os_read":
            return True
        # Reads outside the working directory get a card: Kimi itself expands
        # ``~`` for searches and skips its sensitive-file checks there.
        paths = list(identity[1]["paths"])
        pattern = identity[1].get("pattern")
        if tool_call.get("title") == "Glob" and isinstance(pattern, str):
            if pattern.startswith("/") or any(token in pattern for token in _GLOB_ESCAPES):
                return False
            # The literal directories before the first wildcard must not leave
            # the working directory, for example through a symlink.
            literal = []
            for part in pattern.split("/"):
                if any(char in part for char in "*?["):
                    break
                literal.append(part)
            paths.append(
                os.path.relpath(os.path.realpath(os.path.join(self._cwd, *literal)), self._cwd)
            )
        return all(not os.path.isabs(path) and not path.startswith("..") for path in paths)

    async def _respond_to_agent_request(self, request: dict[str, Any]) -> None:
        # A stopped process gets no answer: the requests it queued go unapproved.
        if self._tripped is None:
            await super()._respond_to_agent_request(request)

    async def _decide_permission(self, params: dict[str, Any]) -> tuple[bool, str | None]:
        if self._tripped is not None:
            return False, None
        self._auto_allow_request = self._silent_ok(params)
        try:
            allowed, option_id = await super()._decide_permission(params)
        finally:
            self._auto_allow_request = False
        tool_call = params.get("toolCall") if isinstance(params.get("toolCall"), dict) else {}
        identity = self._extract_tool_call(params)
        if allowed and identity is not None and isinstance(tool_call.get("toolCallId"), str):
            self._kimi_approved[tool_call["toolCallId"]] = identity
        return allowed, option_id
