"""Sandbox interfaces, registry, and generic helpers."""

from __future__ import annotations

import ast
import base64
import contextlib
import errno
import hashlib
import importlib.util
import ipaddress
import json
import logging
import os
import re
import shlex
import shutil
import site
import socket
import stat
import subprocess
import sys
import sysconfig
import tempfile
import threading
import weakref
from abc import ABC, abstractmethod
from collections.abc import Callable, Iterator, Mapping, MutableMapping, Sequence
from contextlib import suppress
from dataclasses import dataclass, field, replace
from importlib.machinery import all_suffixes
from pathlib import Path
from typing import ClassVar, Protocol, cast

from omnigent.runner.identity import RUNNER_AUTH_SECRET_ENV_VARS, strip_runner_auth_secrets
from omnigent.util.json_types import JsonValue

from .agent_env import DESKTOP_SESSION_ENV_VARS
from .datamodel import (
    CredentialProxySpec,
    CredentialSourceSpec,
    GitSshBinding,
    OSEnvSandboxSpec,
    OSEnvSpec,
    TcpEgressLoopbackBinding,
    TcpEgressRoute,
    WorkspacePin,
)

logger = logging.getLogger(__name__)

# Diagnostic: prepend ``strace -f -y -e trace=file`` to the spawned
# target so the next debug nightly captures every file-related syscall
# (and any EACCES sandbox denials) in the wrapper's stderr. Goes
# through the executor's tee.
_SANDBOX_STRACE_ENV = "OMNIGENT_SANDBOX_STRACE"

# Inherited markers are not proof of containment.
_LAUNCHER_WRAPPED_ENV = "OMNIGENT_LAUNCHER_SPAWN_WRAPPED"

# Hand-off marker for the spawn-time re-exec: the host pass mints the
# private scratch tmpdir, grants it in the profile, and names it here
# so the in-wrap pass adopts that exact dir (instead of minting a
# second, un-granted one) and owns its cleanup on exit. Names the one
# dir the host pass created, so cleanup can never touch a spec-supplied
# write root that merely happens to sit under the system tempdir.
_LAUNCHER_PRIVATE_TMPDIR_ENV = "OMNIGENT_LAUNCHER_SPAWN_PRIVATE_TMPDIR"
_LAUNCHER_ENV_MARKER = "# omnigent-launcher-env-v1:"

# Trusted outer-launcher hint consumed before sandbox environment filtering.
# Active sandbox helpers and launcher targets strip it; unsandboxed children keep it.
HOST_SANDBOX_BACKEND_ENV = "OMNIGENT_HOST_SANDBOX_BACKEND"

# Backends that need a spawn-time wrap (parent-side ``bwrap`` /
# ``sandbox-exec`` invocation) in addition to whatever in-process
# work ``activate_sandbox`` does. ``none`` is a no-op backend so it
# doesn't need a wrap.
_SPAWN_WRAP_BACKENDS = frozenset({"linux_bwrap", "darwin_seatbelt"})
# Top-level workspace dot-entries the masking backends expose when a spec
# leaves ``cwd_allow_hidden`` unset, so a ``.venv`` project works as is.
DEFAULT_CWD_ALLOW_HIDDEN = (".venv",)
_IMPORT_SUFFIXES = tuple(all_suffixes())

_EDITABLE_PTH_IMPORT = re.compile(r"import (__editable__[A-Za-z0-9_]+_finder); \1\.install\(\)\Z")
# Setuptools 84.2.0 generates this import hook in editable installs. Keep the executable
# portion fixed; only the root mappings and finder name vary per install.
_SETUPTOOLS_EDITABLE_FINDER_TEMPLATE = """from __future__ import annotations
import sys
from importlib.machinery import ModuleSpec, PathFinder
from importlib.machinery import all_suffixes as module_suffixes
from importlib.util import spec_from_file_location
from itertools import chain
from pathlib import Path

MAPPING: dict[str, str] = {mapping!r}
NAMESPACES: dict[str, list[str]] = {namespaces!r}
PATH_PLACEHOLDER = {name!r} + ".__path_hook__"


class _EditableFinder:  # MetaPathFinder
    @classmethod
    def find_spec(cls, fullname: str, path=None, target=None) -> ModuleSpec | None:  # type: ignore
        # Top-level packages and modules (we know these exist in the FS)
        if fullname in MAPPING:
            pkg_path = MAPPING[fullname]
            return cls._find_spec(fullname, Path(pkg_path))

        # Handle immediate children modules (required for namespaces to work)
        # To avoid problems with case sensitivity in the file system we delegate
        # to the importlib.machinery implementation.
        parent, _, child = fullname.rpartition(".")
        if parent and parent in MAPPING:
            return PathFinder.find_spec(fullname, path=[MAPPING[parent]])

        # Other levels of nesting should be handled automatically by importlib
        # using the parent path.
        return None

    @classmethod
    def _find_spec(cls, fullname: str, candidate_path: Path) -> ModuleSpec | None:
        init = candidate_path / "__init__.py"
        candidates = (candidate_path.with_suffix(x) for x in module_suffixes())
        for candidate in chain([init], candidates):
            if candidate.exists():
                return spec_from_file_location(fullname, candidate)
        return None


class _EditableNamespaceFinder:  # PathEntryFinder
    @classmethod
    def _path_hook(cls, path) -> type[_EditableNamespaceFinder]:
        if path == PATH_PLACEHOLDER:
            return cls
        raise ImportError

    @classmethod
    def _paths(cls, fullname: str) -> list[str]:
        paths = NAMESPACES[fullname]
        if not paths and fullname in MAPPING:
            paths = [MAPPING[fullname]]
        # Always add placeholder, for 2 reasons:
        # 1. __path__ cannot be empty for the spec to be considered namespace.
        # 2. In the case of nested namespaces, we need to force
        #    import machinery to query _EditableNamespaceFinder again.
        return [*paths, PATH_PLACEHOLDER]

    @classmethod
    def find_spec(cls, fullname: str, target=None) -> ModuleSpec | None:  # type: ignore
        if fullname in NAMESPACES:
            spec = ModuleSpec(fullname, None, is_package=True)
            spec.submodule_search_locations = cls._paths(fullname)
            return spec
        return None

    @classmethod
    def find_module(cls, _fullname) -> None:
        return None


def install():
    if not any(finder == _EditableFinder for finder in sys.meta_path):
        sys.meta_path.append(_EditableFinder)

    if not NAMESPACES:
        return

    if not any(hook == _EditableNamespaceFinder._path_hook for hook in sys.path_hooks):
        # PathEntryFinder is needed to create NamespaceSpec without private APIS
        sys.path_hooks.append(_EditableNamespaceFinder._path_hook)
    if PATH_PLACEHOLDER not in sys.path:
        sys.path.append(PATH_PLACEHOLDER)  # Used just to trigger the path hook
"""
# Setuptools 68.1.2 emits this older finder body. Compare the whole AST so
# only mapping data and the finder name can vary across installations.
_SETUPTOOLS_EDITABLE_FINDER_TEMPLATE_68_1_2 = """import sys
from importlib.machinery import ModuleSpec, PathFinder
from importlib.machinery import all_suffixes as module_suffixes
from importlib.util import spec_from_file_location
from itertools import chain
from pathlib import Path

MAPPING = {mapping!r}
NAMESPACES = {namespaces!r}
PATH_PLACEHOLDER = {name!r} + ".__path_hook__"


class _EditableFinder:  # MetaPathFinder
    @classmethod
    def find_spec(cls, fullname, path=None, target=None):
        # Top-level packages and modules (we know these exist in the FS)
        if fullname in MAPPING:
            pkg_path = MAPPING[fullname]
            return cls._find_spec(fullname, Path(pkg_path))

        # Handle immediate children modules (required for namespaces to work)
        # To avoid problems with case sensitivity in the file system we delegate
        # to the importlib.machinery implementation.
        parent, _, child = fullname.rpartition(".")
        if parent and parent in MAPPING:
            return PathFinder.find_spec(fullname, path=[MAPPING[parent]])

        # Other levels of nesting should be handled automatically by importlib
        # using the parent path.
        return None

    @classmethod
    def _find_spec(cls, fullname, candidate_path):
        init = candidate_path / "__init__.py"
        candidates = (candidate_path.with_suffix(x) for x in module_suffixes())
        for candidate in chain([init], candidates):
            if candidate.exists():
                return spec_from_file_location(fullname, candidate)


class _EditableNamespaceFinder:  # PathEntryFinder
    @classmethod
    def _path_hook(cls, path):
        if path == PATH_PLACEHOLDER:
            return cls
        raise ImportError

    @classmethod
    def _paths(cls, fullname):
        # Ensure __path__ is not empty for the spec to be considered a namespace.
        return NAMESPACES[fullname] or MAPPING.get(fullname) or [PATH_PLACEHOLDER]

    @classmethod
    def find_spec(cls, fullname, target=None):
        if fullname in NAMESPACES:
            spec = ModuleSpec(fullname, None, is_package=True)
            spec.submodule_search_locations = cls._paths(fullname)
            return spec
        return None

    @classmethod
    def find_module(cls, fullname):
        return None


def install():
    if not any(finder == _EditableFinder for finder in sys.meta_path):
        sys.meta_path.append(_EditableFinder)

    if not NAMESPACES:
        return

    if not any(hook == _EditableNamespaceFinder._path_hook for hook in sys.path_hooks):
        # PathEntryFinder is needed to create NamespaceSpec without private APIS
        sys.path_hooks.append(_EditableNamespaceFinder._path_hook)
    if PATH_PLACEHOLDER not in sys.path:
        sys.path.append(PATH_PLACEHOLDER)  # Used just to trigger the path hook
"""
# Earlier releases change only these fixed finder bodies. Keep the variants
# explicit so an edited finder cannot pass by changing arbitrary AST nodes.
_SETUPTOOLS_EDITABLE_FINDER_TEMPLATE_68_0 = _SETUPTOOLS_EDITABLE_FINDER_TEMPLATE_68_1_2.replace(
    "from importlib.machinery import ModuleSpec, PathFinder",
    "from importlib.machinery import ModuleSpec",
).replace(
    """        # Top-level packages and modules (we know these exist in the FS)
        if fullname in MAPPING:
            pkg_path = MAPPING[fullname]
            return cls._find_spec(fullname, Path(pkg_path))

        # Handle immediate children modules (required for namespaces to work)
        # To avoid problems with case sensitivity in the file system we delegate
        # to the importlib.machinery implementation.
        parent, _, child = fullname.rpartition(".")
        if parent and parent in MAPPING:
            return PathFinder.find_spec(fullname, path=[MAPPING[parent]])

        # Other levels of nesting should be handled automatically by importlib
        # using the parent path.
""",
    """        for pkg, pkg_path in reversed(list(MAPPING.items())):
            if fullname == pkg or fullname.startswith(f"{{pkg}}."):
                rest = fullname.replace(pkg, "", 1).strip(".").split(".")
                return cls._find_spec(fullname, Path(pkg_path, *rest))

""",
)
_SETUPTOOLS_EDITABLE_FINDER_TEMPLATE_68_1_0 = _SETUPTOOLS_EDITABLE_FINDER_TEMPLATE_68_1_2.replace(
    """        # Handle immediate children modules (required for namespaces to work)
        # To avoid problems with case sensitivity in the file system we delegate
        # to the importlib.machinery implementation.
        parent, _, child = fullname.rpartition(".")
        if parent and parent in MAPPING:
            return PathFinder.find_spec(fullname, path=[MAPPING[parent]])

        # Other levels of nesting should be handled automatically by importlib
        # using the parent path.
""",
    """        # Nested modules (apparently required for namespaces to work)
        for pkg, pkg_path in reversed(list(MAPPING.items())):
            if fullname.startswith(f"{{pkg}}."):
                return cls._find_nested_spec(fullname, pkg, pkg_path)

""",
).replace(
    "\n\nclass _EditableNamespaceFinder:",
    """
    @classmethod
    def _find_nested_spec(cls, fullname, parent, parent_path):
        '''
        To avoid problems with case sensitivity in the file system we delegate to the
        importlib.machinery implementation.
        '''
        rest = fullname.replace(parent, "", 1).strip(".")
        nested = PathFinder.find_spec(rest, path=[parent_path])
        return nested and spec_from_file_location(
            fullname,
            nested.origin,
            submodule_search_locations=nested.submodule_search_locations
        )


class _EditableNamespaceFinder:""",
)
_SETUPTOOLS_EDITABLE_FINDER_TEMPLATE_68_2 = _SETUPTOOLS_EDITABLE_FINDER_TEMPLATE_68_1_2.replace(
    "def find_spec(cls, fullname, path=None, target=None):\n",
    "def find_spec(cls, fullname, path=None, target=None):\n        extra_path = []\n\n",
    1,
).replace(
    "return PathFinder.find_spec(fullname, path=[MAPPING[parent]])",
    "return PathFinder.find_spec(fullname, path=[MAPPING[parent], *extra_path])",
)
_SETUPTOOLS_EDITABLE_FINDER_TEMPLATE_70 = _SETUPTOOLS_EDITABLE_FINDER_TEMPLATE.replace(
    "def find_spec(cls, fullname: str, path=None, target=None) -> ModuleSpec | None:",
    "def find_spec(cls, fullname: str, _path=None, _target=None) -> ModuleSpec | None:",
    1,
).replace(
    "def find_spec(cls, fullname: str, target=None) -> ModuleSpec | None:",
    "def find_spec(cls, fullname: str, _target=None) -> ModuleSpec | None:",
    1,
)
_STARTUP_HOOK_ENV_VARS = ("COVERAGE_PROCESS_START", "COVERAGE_PROCESS_CONFIG")
_MAX_TRUSTED_RUNTIME_ENTRIES = 250_000


def _json_string_list(values: Sequence[object]) -> list[JsonValue]:
    return cast(list[JsonValue], [str(value) for value in values])


def _parse_tcp_egress_loopback_bindings(raw: object) -> list[TcpEgressLoopbackBinding] | None:
    if raw is None:
        return None
    if not isinstance(raw, list):
        raise ValueError("Invalid tcp_egress_loopback_bindings")
    bindings: list[TcpEgressLoopbackBinding] = []
    for item in raw:
        if not isinstance(item, dict):
            raise ValueError("Invalid tcp_egress_loopback_bindings entry")
        name = item.get("name")
        host = item.get("host")
        loopback_ip = item.get("loopback_ip")
        port = item.get("port")
        if (
            not isinstance(name, str)
            or not name
            or len(name) > 64
            or "\0" in name
            or not isinstance(host, str)
            or not host
            or "\0" in host
            or not isinstance(loopback_ip, str)
            or type(port) is not int
            or not 1 <= port <= 65535
        ):
            raise ValueError("Invalid tcp_egress_loopback_bindings entry")
        try:
            parsed_ip = ipaddress.IPv4Address(loopback_ip)
        except ValueError as exc:
            raise ValueError("Invalid tcp_egress_loopback_bindings loopback_ip") from exc
        if not parsed_ip.is_loopback:
            raise ValueError("tcp_egress_loopback_bindings must use a loopback IPv4 address")
        bindings.append(
            TcpEgressLoopbackBinding(name=name, host=host, loopback_ip=str(parsed_ip), port=port)
        )
    return bindings


@dataclass
class SandboxPolicy:
    """
    Resolved sandbox policy serialized between the parent and helper.

    :param backend_type: The :attr:`SandboxBackend.type_name` of the
        backend that produced this policy, e.g. ``"linux_bwrap"``,
        ``"darwin_seatbelt"``, or ``"none"``.
    :param active: Whether the helper should run any sandbox activation
        for this policy. ``False`` for the ``"none"`` backend.
    :param read_roots: Per-spec read-only allow-list, or ``None`` when
        reads are unrestricted by the policy. The bwrap backend treats
        each entry as an extra ``--ro-bind-try`` mount on top of the
        hermetic root.
    :param write_roots: Directories the helper may write into, e.g.
        the cwd plus the per-helper scratch tmpdir.
    :param write_files: Per-file write grants for non-directory paths
        that can't live in :attr:`write_roots` (bwrap treats these as
        additional ``--bind-try`` mounts).
    :param credential_source_paths: Canonical private credential paths that
        must remain unreadable and unreachable, including through implicit
        runtime mounts. Carried through launcher serialization and policy clones.
    :param allow_network: ``True`` to share the host network namespace,
        ``False`` to isolate (bwrap adds ``--unshare-net``).
    :param cwd_allow_hidden: List of dotfile / dotdir basenames that
        pass through the sandbox view at any depth under cwd. ``"*"``
        explicitly allows every dotpath while retaining symlink escape
        masking. ``None`` lets the backend apply its default.
    :param cwd_hidden_scan_max_entries: Cap on entries the bwrap
        backend's recursive cwd walker visits. Ignored by other
        backends. Pair with :attr:`cwd_hidden_scan_overflow` to
        control behaviour when the cap is reached.
    :param cwd_hidden_scan_overflow: One of ``"error"``, ``"warn"``,
        or ``"unlimited"``. See :class:`OSEnvSandboxSpec` for the
        per-mode semantics.
    :param cwd_hidden_scan_recursive: When ``False`` (default) the
        dotfile / escaping-symlink masker scans only the top level of
        cwd and each read root; when ``True`` it recurses the full
        tree. See :class:`OSEnvSandboxSpec` for the security
        trade-off.
    :param mask_paths: Explicit files/directories the helper must not
        see, resolved to absolute paths by the backend. Masked with
        the same emit shape as the dotfile walker's entries (empty
        dir / empty file). ``None`` means no explicit masks.
    :param env_passthrough: User-declared environment-variable names
        the helper subprocess is allowed to inherit beyond the
        always-passed minimal default
        (:data:`omnigent.inner.os_env._DEFAULT_ENV_PASSTHROUGH`).
        Carried on the policy so every backend that spawns the
        helper applies the same allowlist; the parent-side
        :func:`omnigent.inner.os_env.build_helper_env` reads
        this and strips everything else from the helper's environment
        before ``subprocess.Popen``. ``None`` is treated identically
        to an empty list ("only the defaults pass through").
    :param spawn_env_allowlist: Exact environment-variable names the
        spawning executor deliberately included in the launcher
        subprocess's ``env=``. When set, :func:`run_launcher` prunes
        its inherited environment down to these names (plus internal
        launcher markers) before wrapping / exec-ing the target, so a
        spawn site that regresses to inheriting the full host
        environment cannot leak it into the sandbox.
        ``None`` (the default) skips the prune for spawn sites that
        haven't opted in.
    :param bind_host_proc: Launcher-local bwrap choice. ``None`` means the
        process constructing the final launcher has not resolved it yet.
    :param egress_relay_port: TCP port the in-namespace relay listens
        on (loopback). Set when ``egress_rules`` is active; the helper
        starts a relay daemon on this port at activation time. C1
        hardening: chosen as a random ephemeral port per helper by
        the parent rather than a hardcoded well-known port, so a
        port-squat attacker has to race every helper start instead
        of pre-binding a single known number.
    :param egress_socket_path: Absolute path (inside the namespace) to
        the Unix socket connecting to the parent's egress proxy. The
        relay forwards all traffic through this socket.
    :param deny_unix_socket_paths: Absolute paths to AF_UNIX (pathname)
        sockets the helper must NOT be able to ``connect(2)`` to, even
        when ``allow_network`` is true. Keeps a sandboxed pane from
        reaching back to an unsandboxed control-plane server over a
        socket that lives inside a bound write root (e.g. the managed
        tmux control socket). The bwrap backend overlays
        ``--bind-try /dev/null <path>`` so the path resolves to a
        character device, not a socket, and the connect fails; the
        seatbelt backend (whose default ``allow_network=true`` emits
        ``(allow network*)``, which would otherwise permit the AF_UNIX
        connect) emits an explicit last-match deny for each path.
        ``None`` is treated identically to an empty list, e.g.
        ``[Path("/tmp/omnigent-terminal-ab12/tmux.sock")]``.
    :param mask_scan_skip_roots: Write roots the dotfile / escaping-symlink
        mask scan must skip — the framework's own scratch / runtime dirs
        added post-resolve via :func:`with_additional_write_roots`. These
        hold sandbox scaffolding (the egress ``.egress.sock``, CA bundle,
        credential-proxy files), never pre-existing user secrets, so
        scanning them is both pointless and harmful (masking
        ``.egress.sock`` breaks the egress relay). ``None`` is treated
        identically to an empty list.
    :param read_only_paths: Existing paths re-bound read-only over the write
        grants, so a writable directory can still hold entries a sandboxed
        process must not change. The bwrap backend binds them ``--ro-bind``
        after the write grants; the seatbelt backend denies writes to them
        after the write-grant allows. Set with :func:`with_read_only_paths`.
        ``None`` is treated identically to an empty list.

    Historical note: a previous revision carried an
    ``egress_auth_token`` field shared between the parent (embedded
    as Basic auth in ``HTTP_PROXY``) and the relay (which validated
    a matching ``Proxy-Authorization`` header). That field was
    dropped — see :func:`omnigent.inner.os_env._HelperProcessClient.
    _start_egress_proxy_locked` for the rationale. The token used to
    leak through ``Popen`` argv (visible via ``ps`` to any same-UID
    process) and didn't add real protection given the relay's other
    bind-fails-loud guarantees.
    """

    backend_type: str
    active: bool
    read_roots: list[Path] | None
    write_roots: list[Path]
    write_files: list[Path]
    allow_network: bool
    copy_on_write_roots: list[Path] | None = None
    copy_on_write_namespace: tuple[int, int, int] | None = None
    cwd_allow_hidden: list[str] | None = None
    cwd_hidden_scan_max_entries: int = 50000
    cwd_hidden_scan_overflow: str = "warn"
    cwd_hidden_scan_recursive: bool = False
    mask_paths: list[Path] | None = None
    env_passthrough: list[str] | None = None
    spawn_env_allowlist: list[str] | None = None
    bind_host_proc: bool | None = None
    egress_relay_port: int | None = None
    egress_socket_path: str | None = None
    git_ssh_socket_path: str | None = None
    tcp_egress_socket_path: str | None = None
    # Linux-only parent-owned /etc/hosts overlay and per-host loopback listeners.
    tcp_egress_hosts_path: str | None = None
    tcp_egress_loopback_bindings: list[TcpEgressLoopbackBinding] | None = None
    deny_unix_socket_paths: list[Path] | None = None
    credential_source_paths: list[Path] | None = None
    # Parent-side only: the resolved credential-proxy policy. Read in
    # ``_HelperProcessClient._start_locked`` (parent) to mint synthetic
    # placeholders and proxy rewrite rules. Intentionally NOT carried in
    # ``to_jsonable`` / ``from_jsonable`` — the helper receives only the
    # non-secret synthetic payload over the config FD, and resolved
    # secrets never touch the policy that serialises into logs / dumps.
    credential_proxy: CredentialProxySpec | None = None
    git_ssh: list[GitSshBinding] | None = None
    tcp_egress: list[TcpEgressRoute] | None = None
    # Framework scratch roots must survive launcher serialization without
    # masking their private runtime files, including the egress socket.
    mask_scan_skip_roots: list[Path] | None = None
    # Existing paths re-bound read-only over the write grants, so a
    # writable directory can still hold entries the helper must not change.
    read_only_paths: list[Path] | None = None
    docker_build: bool = False
    # The pinned workspace this policy launches into. Every spawn re-checks it.
    # Excluded from equality so a lease keeps its helper when the pin is attached.
    workspace_pin: WorkspacePin | None = field(default=None, compare=False)

    def to_jsonable(self) -> dict[str, JsonValue]:
        result: dict[str, JsonValue] = {
            "backend_type": self.backend_type,
            "active": self.active,
            "read_roots": (
                _json_string_list(self.read_roots) if self.read_roots is not None else None
            ),
            "copy_on_write_roots": _json_string_list(self.copy_on_write_roots or []),
            "copy_on_write_namespace": (
                cast(list[JsonValue], list(self.copy_on_write_namespace))
                if self.copy_on_write_namespace
                else None
            ),
            "write_roots": _json_string_list(self.write_roots),
            "write_files": _json_string_list(self.write_files),
            "allow_network": self.allow_network,
            "cwd_allow_hidden": (
                _json_string_list(self.cwd_allow_hidden)
                if self.cwd_allow_hidden is not None
                else None
            ),
            "cwd_hidden_scan_max_entries": self.cwd_hidden_scan_max_entries,
            "cwd_hidden_scan_overflow": self.cwd_hidden_scan_overflow,
            "cwd_hidden_scan_recursive": self.cwd_hidden_scan_recursive,
            "mask_paths": (
                _json_string_list(self.mask_paths) if self.mask_paths is not None else None
            ),
            "env_passthrough": (
                _json_string_list(self.env_passthrough)
                if self.env_passthrough is not None
                else None
            ),
            "spawn_env_allowlist": (
                _json_string_list(self.spawn_env_allowlist)
                if self.spawn_env_allowlist is not None
                else None
            ),
            "bind_host_proc": self.bind_host_proc,
            "egress_relay_port": self.egress_relay_port,
            "egress_socket_path": self.egress_socket_path,
            "git_ssh_socket_path": self.git_ssh_socket_path,
            "tcp_egress_socket_path": self.tcp_egress_socket_path,
            "tcp_egress_hosts_path": self.tcp_egress_hosts_path,
            "tcp_egress_loopback_bindings": (
                cast(
                    list[JsonValue],
                    [
                        {
                            "name": binding.name,
                            "host": binding.host,
                            "loopback_ip": binding.loopback_ip,
                            "port": binding.port,
                        }
                        for binding in self.tcp_egress_loopback_bindings
                    ],
                )
                if self.tcp_egress_loopback_bindings is not None
                else None
            ),
            "deny_unix_socket_paths": (
                _json_string_list(self.deny_unix_socket_paths)
                if self.deny_unix_socket_paths is not None
                else None
            ),
            "credential_source_paths": (
                _json_string_list(self.credential_source_paths)
                if self.credential_source_paths is not None
                else None
            ),
            "mask_scan_skip_roots": _json_string_list(self.mask_scan_skip_roots or []),
            "read_only_paths": _json_string_list(self.read_only_paths or []),
            "workspace_pin": (
                {
                    "path": self.workspace_pin.path,
                    "device": self.workspace_pin.device,
                    "inode": self.workspace_pin.inode,
                }
                if self.workspace_pin is not None
                else None
            ),
        }
        if self.docker_build:
            result["docker_build"] = True
        return result

    @classmethod
    def from_jsonable(cls, data: dict[str, JsonValue]) -> SandboxPolicy:
        from .datamodel import parse_docker_build

        docker_build = parse_docker_build(data.get("docker_build", False))
        read_roots_data = data.get("read_roots")
        read_roots = None
        if isinstance(read_roots_data, list):
            read_roots = [Path(str(root)) for root in read_roots_data]
        write_roots_data = data.get("write_roots", [])
        write_files_data = data.get("write_files", [])
        if not isinstance(write_roots_data, list):
            write_roots_data = []
        if not isinstance(write_files_data, list):
            write_files_data = []
        cwd_allow_hidden_data = data.get("cwd_allow_hidden")
        cwd_allow_hidden: list[str] | None = None
        if isinstance(cwd_allow_hidden_data, list):
            cwd_allow_hidden = [str(name) for name in cwd_allow_hidden_data]
        # Narrow scan-cap fields defensively — ``data`` is a generic
        # JSON map that could carry any value at runtime even though
        # the spec parser already validated the source. The typed
        # field needs an int, so fall back to the dataclass default
        # when the encoded value isn't usable.
        max_entries_raw = data.get("cwd_hidden_scan_max_entries", 50000)
        max_entries = max_entries_raw if isinstance(max_entries_raw, int) else 50000
        overflow_raw = data.get("cwd_hidden_scan_overflow", "warn")
        overflow = overflow_raw if isinstance(overflow_raw, str) else "warn"
        recursive_raw = data.get("cwd_hidden_scan_recursive", False)
        recursive = recursive_raw if isinstance(recursive_raw, bool) else False
        bind_host_proc_raw = data.get("bind_host_proc")
        bind_host_proc = bind_host_proc_raw if isinstance(bind_host_proc_raw, bool) else None
        mask_paths_data = data.get("mask_paths")
        mask_paths: list[Path] | None = None
        if isinstance(mask_paths_data, list):
            mask_paths = [Path(str(path)) for path in mask_paths_data]
        env_passthrough_data = data.get("env_passthrough")
        env_passthrough: list[str] | None = None
        if isinstance(env_passthrough_data, list):
            env_passthrough = [str(name) for name in env_passthrough_data]
        spawn_env_allowlist_data = data.get("spawn_env_allowlist")
        spawn_env_allowlist: list[str] | None = None
        if isinstance(spawn_env_allowlist_data, list):
            spawn_env_allowlist = [str(name) for name in spawn_env_allowlist_data]
        egress_relay_port_raw = data.get("egress_relay_port")
        egress_relay_port: int | None = (
            int(egress_relay_port_raw) if isinstance(egress_relay_port_raw, (int, float)) else None
        )
        egress_socket_path_raw = data.get("egress_socket_path")
        egress_socket_path: str | None = (
            str(egress_socket_path_raw) if egress_socket_path_raw is not None else None
        )
        git_ssh_socket_path_raw = data.get("git_ssh_socket_path")
        git_ssh_socket_path = (
            str(git_ssh_socket_path_raw) if git_ssh_socket_path_raw is not None else None
        )
        tcp_egress_socket_path_raw = data.get("tcp_egress_socket_path")
        tcp_egress_socket_path = (
            str(tcp_egress_socket_path_raw) if tcp_egress_socket_path_raw is not None else None
        )
        tcp_egress_hosts_path_raw = data.get("tcp_egress_hosts_path")
        tcp_egress_hosts_path = (
            str(tcp_egress_hosts_path_raw) if tcp_egress_hosts_path_raw is not None else None
        )
        tcp_egress_loopback_bindings = _parse_tcp_egress_loopback_bindings(
            data.get("tcp_egress_loopback_bindings")
        )
        deny_unix_socket_paths_data = data.get("deny_unix_socket_paths")
        deny_unix_socket_paths: list[Path] | None = None
        if isinstance(deny_unix_socket_paths_data, list):
            deny_unix_socket_paths = [Path(str(path)) for path in deny_unix_socket_paths_data]
        credential_source_paths_data = data.get("credential_source_paths")
        credential_source_paths = (
            [Path(str(path)) for path in credential_source_paths_data]
            if isinstance(credential_source_paths_data, list)
            else None
        )
        mask_scan_skip_data = data.get("mask_scan_skip_roots", [])
        if not isinstance(mask_scan_skip_data, list) or any(
            not isinstance(path, str) for path in mask_scan_skip_data
        ):
            raise ValueError("Invalid mask_scan_skip_roots")
        read_only_data = data.get("read_only_paths", [])
        if not isinstance(read_only_data, list) or any(
            not isinstance(p, str) for p in read_only_data
        ):
            raise ValueError("Invalid read_only_paths")
        cow_roots = data.get("copy_on_write_roots", [])
        if not isinstance(cow_roots, list) or any(not isinstance(p, str) for p in cow_roots):
            raise ValueError("Invalid copy_on_write_roots")
        cow_namespace = data.get("copy_on_write_namespace")
        namespace = None
        if cow_namespace is not None:
            from omnigent.sandbox.copy_on_write import parse_namespace

            namespace = parse_namespace(cow_namespace)
        return cls(
            copy_on_write_roots=[Path(str(p)) for p in cow_roots] or None,
            copy_on_write_namespace=namespace,
            backend_type=str(data.get("backend_type", "none")),
            active=bool(data.get("active", False)),
            docker_build=docker_build,
            read_roots=read_roots,
            write_roots=[Path(str(root)) for root in write_roots_data],
            write_files=[Path(str(path)) for path in write_files_data],
            allow_network=bool(data.get("allow_network", True)),
            cwd_allow_hidden=cwd_allow_hidden,
            cwd_hidden_scan_max_entries=max_entries,
            cwd_hidden_scan_overflow=overflow,
            cwd_hidden_scan_recursive=recursive,
            mask_paths=mask_paths,
            env_passthrough=env_passthrough,
            spawn_env_allowlist=spawn_env_allowlist,
            bind_host_proc=bind_host_proc,
            egress_relay_port=egress_relay_port,
            egress_socket_path=egress_socket_path,
            git_ssh_socket_path=git_ssh_socket_path,
            tcp_egress_socket_path=tcp_egress_socket_path,
            tcp_egress_hosts_path=tcp_egress_hosts_path,
            tcp_egress_loopback_bindings=tcp_egress_loopback_bindings,
            deny_unix_socket_paths=deny_unix_socket_paths,
            credential_source_paths=credential_source_paths,
            mask_scan_skip_roots=[Path(str(path)) for path in mask_scan_skip_data] or None,
            read_only_paths=[Path(str(path)) for path in read_only_data] or None,
            workspace_pin=_workspace_pin_from_jsonable(data.get("workspace_pin")),
        )


def _workspace_pin_from_jsonable(data: JsonValue) -> WorkspacePin | None:
    if data is None:
        return None
    if not isinstance(data, dict):
        raise ValueError("Invalid workspace_pin")
    path, device, inode = data.get("path"), data.get("device"), data.get("inode")
    if not isinstance(path, str) or not isinstance(device, int) or not isinstance(inode, int):
        raise ValueError("Invalid workspace_pin")
    return WorkspacePin(path=path, device=device, inode=inode)


class ContainmentHandle(Protocol):
    """A releasable handle for post-spawn containment (e.g. a Job Object).

    Returned by :meth:`SandboxBackend.post_spawn` and held by the parent for
    the helper's lifetime. ``close()`` releases the resource; for a Windows
    Job Object configured with kill-on-close, that terminates the contained
    process tree.
    """

    def close(self) -> None:
        pass


class SandboxBackend(ABC):
    """
    Backend interface for host sandbox implementations.

    All built-in backends are **spawn-time** backends (e.g.
    ``linux_bwrap``, ``darwin_seatbelt``): they launch the helper
    subprocess *through* a sandbox launcher (bubblewrap, sandbox-exec,
    etc.) so the kernel sets up namespaces / mount views before the
    helper executes. They override :meth:`wrap_launcher_argv` to
    prepend the launcher and may additionally use :meth:`activate` for
    in-process hardening that runs after the launcher (e.g. seccomp
    filters layered on top of the namespace).

    The interface still permits **in-process** backends that apply
    syscalls to the current process inside :meth:`activate` and keep
    the no-op :meth:`wrap_launcher_argv` default, but none ship today.
    """

    type_name: str

    @abstractmethod
    def resolve(self, spec: OSEnvSpec, cwd: Path) -> SandboxPolicy:
        raise NotImplementedError

    @abstractmethod
    def activate(self, policy: SandboxPolicy) -> None:
        raise NotImplementedError

    def wrap_launcher_argv(
        self,
        argv: list[str],
        policy: SandboxPolicy,
        cwd: Path,
        chdir: Path | None = None,
        target: str | None = None,
    ) -> list[str]:
        """
        Wrap *argv* with whatever launcher the backend needs at spawn
        time, or return *argv* unchanged for backends that sandbox
        in-process from :meth:`activate`.

        Called by :class:`omnigent.inner.os_env._HelperProcessClient`
        on the parent side immediately before ``subprocess.Popen`` so
        the wrap can prepend a sandbox launcher (e.g. ``bwrap`` plus
        its mount/namespace flags). The default is a no-op so existing
        backends keep working without overriding anything.

        :param argv: The unwrapped command argv the parent intends to
            spawn, e.g. ``[sys.executable, "-m",
            "omnigent.inner.os_env", "helper", "<encoded>"]``.
        :param policy: The resolved :class:`SandboxPolicy` (the same
            object that will be passed to :meth:`activate` inside the
            helper). Backends that need read/write roots, the
            scratch tmpdir, or ``allow_network`` to shape their
            launcher args read them from here.
        :param cwd: Workspace directory the helper was launched from.
            Backends that bind-mount (bwrap) use this verbatim and
            should keep it exposed even when *chdir* differs.
        :param chdir: Optional separate ``--chdir`` target. When
            ``None``, the helper starts in *cwd*. When set (e.g. for
            ``OSEnvSpec.start_in_scratch``), the launcher chdirs
            there on entry. In-process backends may ignore this.
        :param target: Absolute path to the binary that the launcher
            will exec as its final target (e.g. the ``claude`` CLI).
            When set, the backend must ensure this path is reachable
            inside the sandbox namespace — for bwrap this means
            bind-mounting the target's directory chain just as it does
            for ``argv[0]`` (the Python interpreter). ``None`` when
            the target is already covered by the default mounts (e.g.
            ``/usr/bin/something``).
        :returns: The (possibly wrapped) argv. The default
            implementation returns *argv* unchanged.
        """
        del policy, cwd, chdir, target
        return argv

    def prepare_launcher_policy(self, policy: SandboxPolicy) -> SandboxPolicy:
        """Resolve host-local policy immediately before launcher construction."""
        return policy

    def prepare_launcher_filesystem(self, policy: SandboxPolicy, cwd: Path) -> None:
        """Materialize approved bind sources before capturing launch identities."""
        del policy, cwd

    def launch_fingerprint(
        self,
        argv: list[str],
        policy: SandboxPolicy,
        cwd: Path,
        chdir: Path | None = None,
    ) -> object:
        """
        Return what :meth:`wrap_launcher_argv` derives from the host filesystem.

        Launch-time masks (e.g. dotfiles found by the cwd scan) are fixed
        for a helper's lifetime, so a long-lived helper is relaunched once
        this value changes. The default ``None`` does not promise stability,
        so reusable helpers relaunch before each request. Backends whose launch
        is independent of filesystem state can return an empty tuple.

        :param argv: The unwrapped argv the helper was launched with.
        :param policy: The policy the helper was launched with.
        :param cwd: Workspace directory the helper was launched from.
        :param chdir: Optional separate start directory.
        :returns: A comparable value, or ``None``.
        """
        del argv, policy, cwd, chdir
        return None

    def post_spawn(self, policy: SandboxPolicy, pid: int) -> ContainmentHandle | None:
        """
        Apply post-spawn containment to a just-launched helper process.

        Called by :class:`omnigent.inner.os_env._HelperProcessClient` on
        the parent side immediately after ``subprocess.Popen`` returns,
        for active policies. Unlike :meth:`wrap_launcher_argv` (which
        prepends a launcher *before* exec), this hook acts on an
        already-running ``pid`` — the model Windows Job Objects require,
        since a process is assigned to a job only after it exists.

        :param policy: The resolved :class:`SandboxPolicy`.
        :param pid: OS process id of the just-spawned helper.
        :returns: An optional :class:`ContainmentHandle` releasing the
            containment resource (e.g. the Job Object handle) on
            ``close()``. The caller holds it for the helper's lifetime
            and closes it on teardown. The default returns ``None``.
        """
        del policy, pid
        return None


_BACKENDS: dict[str, SandboxBackend] = {}


def register_backend(backend: SandboxBackend) -> None:
    _BACKENDS[backend.type_name] = backend


def _resolve_grant_root(cwd: Path, root: str) -> Path:
    """Resolve a spec-supplied path grant against *cwd*.

    Expands ``~`` but intentionally NOT ``$VAR`` -- env-var expansion at
    resolve time is a grant-widening lever when an attacker can shape the
    parent environment (mirrors the hardening in
    :func:`omnigent.inner.bwrap_sandbox._resolve_root`). Relative entries
    resolve against *cwd*; the result is absolute and symlink-normalised
    (``strict=False`` -- a granted path need not exist yet). Callers compare
    already-resolved target paths against these roots, so traversal via
    symlinks or ``..`` cannot escape a grant.

    :param cwd: The environment's working directory; relative grants resolve
        against it.
    :param root: The raw path string from the spec, e.g. ``"~/code"`` or
        ``"../sibling"``.
    :returns: An absolute, normalised :class:`Path`.
    """
    if "$" in root:
        logger.warning(
            "sandbox: grant path %r contains '$', which is NOT expanded "
            "against the parent environment (security hardening -- env-var "
            "expansion was a grant-widening lever). Use a literal path or ~.",
            root,
        )
    expanded = os.path.expanduser(root)
    if Path(expanded).is_absolute() or ".." in Path(root).parts:
        return Path(os.path.realpath(os.path.join(cwd, expanded)))
    return Path(_contained_relative_grant(cwd, root, expanded))


def _check_relative_grant_containment(cwd: Path, root: str) -> None:
    """Reject a relative grant whose resolved target leaves *cwd*.

    Absolute, ``~``, and ``..`` grants are not checked here.
    """
    expanded = os.path.expanduser(root)
    if Path(expanded).is_absolute() or ".." in Path(root).parts:
        return
    _contained_relative_grant(cwd, root, expanded)


def _contained_relative_grant(cwd: Path, root: str, expanded: str) -> str:
    """Return the real path of a relative grant under *cwd*, or raise when it escapes."""
    base = os.path.realpath(cwd)
    resolved = contained_realpath(os.path.join(base, expanded), containment_prefix(base))
    if resolved is None:
        raise ValueError(
            f"relative sandbox grant resolves outside its working directory: {root!r}"
        )
    return resolved


class HarnessSandboxValidationError(ValueError):
    """A policy rejection with fixed client guidance separate from diagnostic details."""

    _GUIDANCE: ClassVar[dict[str, str]] = {
        "decode": "The requested sandbox policy is invalid. Check its configuration and retry.",
        "type": "The selected harness supports only os_env.type=caller_process.",
        "fork": "The selected harness does not support os_env.fork.",
        "start_in_scratch": "The selected harness does not support os_env.start_in_scratch.",
        "cwd": "The working directory conflicts with os_env.cwd.",
        "cwd_unavailable": (
            "The working directory is unavailable. Choose an existing workspace and retry."
        ),
        "windows": (
            "The selected harness cannot enforce filesystem or network policy "
            "with windows_jobobject."
        ),
        "none_network": "Sandbox type 'none' cannot enforce network restrictions.",
        "copy_on_write": "The selected harness requires linux_bwrap for copy_on_write.",
        "egress_rules": "The selected harness does not support os_env.sandbox.egress_rules.",
        "credential_proxy": (
            "The selected harness does not support os_env.sandbox.credential_proxy."
        ),
        "provider_transport": (
            "Sandboxed Claude requires an Anthropic-compatible API. "
            "Disable Bedrock, Vertex or Foundry transport settings and retry."
        ),
        "model_access": (
            "Brokered Claude model access requires an Omnigent-owned worker environment; "
            "this configuration is not supported."
        ),
        "git_ssh": "The selected harness does not support os_env.sandbox.git_ssh.",
        "tcp_egress": (
            "Inner harnesses cannot enforce worker-wide os_env.sandbox.tcp_egress. "
            "sys_os_shell shares the worker policy. Terminal-local tcp_egress applies only "
            "to terminal traffic; keep the required worker confinement."
        ),
        "scan_limit": "os_env.sandbox.cwd_hidden_scan_max_entries must be a positive integer.",
        "scan_overflow": (
            "os_env.sandbox.cwd_hidden_scan_overflow must be error, warn or unlimited."
        ),
        "sandbox": (
            "The selected harness cannot enforce os_env.sandbox. Choose a sandbox-capable harness."
        ),
    }

    def __init__(self, message: str, *, reason: str = "invalid") -> None:
        super().__init__(message)
        self.reason = reason

    @property
    def client_message(self) -> str:
        return self._GUIDANCE.get(self.reason, "The requested sandbox policy cannot be enforced.")


class HarnessSandboxPreparationError(OSError):
    """Containment setup failed; keep its diagnostic separate from client guidance."""

    client_message = (
        "The requested sandbox could not be prepared. "
        "Check the host sandbox configuration and retry."
    )

    def __init__(self, message: str, *, client_message: str | None = None) -> None:
        super().__init__(message)
        if client_message is not None:
            self.client_message = client_message


@contextlib.contextmanager
def harness_sandbox_preparation() -> Iterator[None]:
    """Classify setup diagnostics while preserving policy, authentication, and cancellation."""
    from .model_auth import ProviderAuthRequired

    try:
        yield
    except (HarnessSandboxValidationError, HarnessSandboxPreparationError, ProviderAuthRequired):
        raise
    except WorkspaceLinkRefused as exc:
        # The refusal names the link, its grant and the fix, which is what a harness user needs.
        raise HarnessSandboxPreparationError(str(exc), client_message=str(exc)) from exc
    except Exception as exc:
        raise HarnessSandboxPreparationError(str(exc)) from exc


def validate_harness_sandbox(
    spec: OSEnvSpec,
    harness: str,
    *,
    cwd: Path | None = None,
    supports_egress_rules: bool = False,
    supports_credential_proxy: bool = False,
) -> None:
    """Reject policy features a harness cannot enforce before starting its worker."""
    if spec.type != "caller_process":
        raise HarnessSandboxValidationError(
            f"{harness} does not support os_env.type={spec.type!r}", reason="type"
        )
    for feature in ("fork", "start_in_scratch"):
        if getattr(spec, feature):
            raise HarnessSandboxValidationError(
                f"{harness} does not support os_env.{feature}", reason=feature
            )
    sandbox = spec.sandbox or _default_sandbox_for_platform()
    from .os_env_serialization import validate_sandbox_scan_options

    validate_sandbox_scan_options(sandbox)
    # Relative declarations do not override the selected session workspace.
    if (
        cwd is not None
        and spec.cwd
        and Path(spec.cwd).expanduser().is_absolute()
        and sandbox.type != "none"
        and not cwd.resolve(strict=False).is_relative_to(_resolve_grant_root(cwd, spec.cwd))
    ):
        raise HarnessSandboxValidationError(
            f"{harness}: working directory conflicts with os_env.cwd", reason="cwd"
        )
    if sandbox.type == "windows_jobobject":
        raise HarnessSandboxValidationError(
            f"{harness} cannot enforce filesystem or network policy with windows_jobobject",
            reason="windows",
        )
    if sandbox.type == "none" and (
        not sandbox.allow_network
        or sandbox.requires_network_enforcement
        or sandbox.credential_proxy
    ):
        raise HarnessSandboxValidationError(
            f"{harness}: sandbox type 'none' cannot enforce network restrictions",
            reason="none_network",
        )
    if sandbox.type != "linux_bwrap" and any(
        grant.copy_on_write for grant in sandbox.write_path_specs
    ):
        raise HarnessSandboxValidationError(
            f"{harness} does not support copy_on_write with {sandbox.type!r}",
            reason="copy_on_write",
        )
    if sandbox.tcp_egress is not None:
        raise HarnessSandboxValidationError(
            f"{harness} does not support os_env.sandbox.tcp_egress", reason="tcp_egress"
        )
    for feature, supported in (
        ("egress_rules", supports_egress_rules),
        ("credential_proxy", supports_credential_proxy),
        ("git_ssh", False),
    ):
        if getattr(sandbox, feature) and not supported:
            raise HarnessSandboxValidationError(
                f"{harness} does not support os_env.sandbox.{feature}", reason=feature
            )


class UnsupportedHarnessSandboxError(HarnessSandboxValidationError):
    """The selected adapter cannot install requested process confinement."""

    def __init__(self, message: str) -> None:
        super().__init__(message, reason="sandbox")


def reject_unsupported_harness_sandbox(spec: OSEnvSpec | None, harness: str) -> None:
    """Prevent native tools from ignoring a sandbox the adapter cannot install."""
    if spec is None:
        return
    validate_harness_sandbox(spec, harness)
    if spec.sandbox is None or spec.sandbox.type != "none":
        raise UnsupportedHarnessSandboxError(
            f"{harness} cannot enforce os_env.sandbox; choose a sandbox-capable harness"
        )


def sandbox_hides_workspace_entry(spec: OSEnvSpec | None, name: str) -> bool:
    """
    Whether the effective sandbox masks a top-level workspace entry from file tools.

    The masking backends hide every dot-entry whose basename the spec's
    ``cwd_allow_hidden`` (default :data:`DEFAULT_CWD_ALLOW_HIDDEN`) omits.
    Any explicit ``mask_paths`` count as hiding it, conservatively.

    :param spec: The OS environment, or ``None`` when the runner falls back to
        the platform-default sandbox.
    :param name: The entry's basename, e.g. ``".omnigent"``.
    :returns: True when sandboxed file tools cannot see the entry.
    """
    sandbox = (spec.sandbox if spec is not None else None) or _default_sandbox_for_platform()
    if sandbox.type not in _SPAWN_WRAP_BACKENDS:
        return False
    if sandbox.mask_paths:
        return True
    if not name.startswith("."):
        return False
    allowed = (
        sandbox.cwd_allow_hidden
        if sandbox.cwd_allow_hidden is not None
        else DEFAULT_CWD_ALLOW_HIDDEN
    )
    return "*" not in allowed and name not in allowed


def resolve_sandbox(spec: OSEnvSpec, cwd: Path) -> SandboxPolicy:
    sandbox_spec = spec.sandbox or _default_sandbox_for_platform()
    if sandbox_spec.docker_build:
        from omnigent.sandbox.docker_build import docker_build_diagnostics, inspect_build_host

        reasons = docker_build_diagnostics(inspect_build_host(sandbox_spec.type))
        logger.warning("Docker builds are unavailable: %s", "; ".join(reasons))
    if sandbox_spec.git_ssh:
        if sandbox_spec.type not in ("linux_bwrap", "darwin_seatbelt"):
            raise ValueError("git_ssh requires linux_bwrap or darwin_seatbelt")
        from .git_ssh import normalize_git_ssh_bindings

        sandbox_spec = replace(
            sandbox_spec, git_ssh=normalize_git_ssh_bindings(sandbox_spec.git_ssh)
        )
        spec = replace(spec, sandbox=sandbox_spec)
    if sandbox_spec.tcp_egress is not None:
        if sandbox_spec.type not in ("linux_bwrap", "darwin_seatbelt"):
            raise ValueError("tcp_egress requires linux_bwrap or darwin_seatbelt")
        from .tcp_egress_policy import normalize_tcp_egress

        sandbox_spec = replace(
            sandbox_spec,
            tcp_egress=normalize_tcp_egress(
                sandbox_spec.tcp_egress, egress_rules=sandbox_spec.egress_rules or ()
            ),
        )
        spec = replace(spec, sandbox=sandbox_spec)
    if sandbox_spec.type != "linux_bwrap" and any(
        grant.copy_on_write for grant in sandbox_spec.write_path_specs
    ):
        raise ValueError("copy_on_write requires sandbox.type=linux_bwrap")
    if sandbox_spec.type == "none":
        # ``sandbox.type: none`` runs the helper UNSANDBOXED, so path grants
        # cannot *restrict* the (unconfined) shell -- a network restriction is
        # still meaningless here and rejected. But ``read_paths`` /
        # ``write_paths`` / ``write_files`` ARE honoured as explicit
        # FILE-TOOL reach grants: they are the opt-in that lets
        # ``sys_os_read`` / ``sys_os_write`` / ``sys_os_edit`` reach declared
        # paths OUTSIDE the workspace root (enforced by ``_assert_within_reach``
        # in ``os_env.py``). With none declared, ``read_roots``/``write_roots``
        # stay empty and the file tools remain confined to cwd exactly as
        # before -- the default is byte-for-byte unchanged.
        if sandbox_spec.allow_network is False:
            raise ValueError("sandbox type 'none' cannot restrict network")
        read_roots = (
            [_resolve_grant_root(cwd, root) for root in sandbox_spec.read_paths]
            if sandbox_spec.read_paths is not None
            else None
        )
        write_roots = [
            _resolve_grant_root(cwd, grant.path) for grant in sandbox_spec.write_path_specs
        ]
        write_files = [_resolve_grant_root(cwd, root) for root in (sandbox_spec.write_files or [])]
        return SandboxPolicy(
            backend_type="none",
            docker_build=sandbox_spec.docker_build,
            active=False,
            read_roots=read_roots,
            write_roots=write_roots,
            write_files=write_files,
            allow_network=True,
        )
    policy = _get_backend(sandbox_spec.type).resolve(spec, cwd)
    if sandbox_spec.docker_build:
        policy.docker_build = True
    if policy.tcp_egress:
        policy = replace(policy, allow_network=False)
    if policy.credential_proxy is not None:
        for entry in policy.credential_proxy.entries:
            if (
                entry.source.kind == "unix_socket"
                or entry.source.refresh_interval_seconds is not None
            ):
                protect_credential_source(entry.source, policy, cwd=cwd)
        for mtls_entry in policy.credential_proxy.mtls:
            if mtls_entry.cert_file is not None:
                protect_rotating_credential_source(
                    CredentialSourceSpec(kind="file", path=mtls_entry.cert_file),
                    policy,
                    cwd=cwd,
                )
            if mtls_entry.key_file is not None:
                protect_rotating_credential_source(
                    CredentialSourceSpec(kind="file", path=mtls_entry.key_file),
                    policy,
                    cwd=cwd,
                )
            if mtls_entry.ca_file is not None:
                protect_trust_anchor_source(mtls_entry.ca_file, policy)
    if policy.git_ssh:
        for binding in policy.git_ssh:
            for path in (binding.identity_file, binding.known_hosts_file):
                protect_credential_source(
                    CredentialSourceSpec(kind="file", path=path), policy, cwd=cwd
                )
    if policy.copy_on_write_roots:
        from omnigent.sandbox.copy_on_write import attach_shared_environment

        attach_shared_environment(policy)
    return with_registered_workspace_pin(policy, cwd)


def _assert_outside_writable_grants(path: Path, sandbox: SandboxPolicy, *, label: str) -> None:
    """Reject *path* if it (or any ancestor) overlaps a sandbox write grant or is hard-linked."""
    roots = tuple(root.resolve() for root in sandbox.write_roots)
    files = tuple(allowed.resolve() for allowed in sandbox.write_files)
    for component in (path, *path.parents):
        for candidate in (component.absolute(), component.resolve()):
            writable_grant = next(
                (root for root in roots if candidate.is_relative_to(root)),
                candidate if candidate in files else None,
            )
            if writable_grant is not None:
                raise ValueError(
                    f"{label} must stay outside sandbox-writable paths: "
                    f"source {str(path)!r} conflicts with grant {str(writable_grant)!r}"
                )
    if path.exists() and not path.is_dir() and path.stat().st_nlink != 1:
        raise ValueError(f"{label} must not be hard-linked")


def protect_credential_source(
    source: CredentialSourceSpec,
    sandbox: SandboxPolicy | None,
    *,
    cwd: Path | None = None,
    _resolved_read_roots: list[Path] | None = None,
) -> Path:
    """Validate private source placement and carry its canonical path into every launcher."""
    if sandbox is None or not sandbox.active:
        raise ValueError("credential refresh requires an active sandbox policy")
    if source.kind not in ("file", "unix_socket") or not source.path:
        raise ValueError("credential refresh requires a file or unix_socket source")
    if sandbox.backend_type not in _SPAWN_WRAP_BACKENDS:
        raise ValueError("credential refresh requires a filesystem-confined sandbox")
    path = Path(source.path).expanduser()
    if not path.is_absolute():
        raise ValueError("refresh source must use an absolute path")
    _assert_outside_writable_grants(path, sandbox, label="refresh source")
    read_roots = (
        *(root.resolve() for root in (sandbox.read_roots or [])),
        (cwd or Path.cwd()).resolve(),
    )
    if _resolved_read_roots is not None:
        _resolved_read_roots.extend(read_roots)
    for component in (path, *path.parents):
        for candidate in (component.absolute(), component.resolve()):
            readable_grant = next(
                (root for root in read_roots if candidate.is_relative_to(root)), None
            )
            if readable_grant is not None:
                raise ValueError(
                    "refresh source must stay outside sandbox-readable paths: "
                    f"source {str(path)!r} conflicts with grant {str(readable_grant)!r}"
                )
    canonical = path.resolve()
    if sandbox.credential_source_paths is None:
        sandbox.credential_source_paths = []
    if canonical not in sandbox.credential_source_paths:
        sandbox.credential_source_paths.append(canonical)
    return canonical


_BROAD_SYSTEM_ROOTS = frozenset(
    {
        Path("/"),
        Path("/etc"),
        Path("/opt"),
        Path("/tmp"),
        Path("/private"),
        Path("/private/etc"),
        Path("/private/tmp"),
        Path("/private/var"),
        Path("/private/var/folders"),
        Path("/usr"),
        Path("/var"),
        Path("/Users"),
        Path("/home"),
    }
)
_OS_PLATFORM_SYMLINKS = frozenset({Path("/var"), Path("/tmp"), Path("/etc"), Path("/home")})


def _find_symlink_rotation_root(path: Path) -> Path | None:
    """Return the stable non-symlink ancestor covering a symlinked credential path, or None."""
    parts = path.parts
    if not parts:
        return None
    current = Path(parts[0])
    symlink_parent: Path | None = None
    for part in parts[1:]:
        current = current / part
        if current.is_symlink() and current not in _OS_PLATFORM_SYMLINKS:
            symlink_parent = current.parent.resolve()
            break
    if symlink_parent is None:
        return None
    canonical_target = path.resolve()
    return Path(os.path.commonpath([str(symlink_parent), str(canonical_target)]))


def protect_rotating_credential_source(
    source: CredentialSourceSpec, sandbox: SandboxPolicy | None, *, cwd: Path | None = None
) -> tuple[Path, Path]:
    """Protect a credential file that may rotate on disk while the sandbox is running.

    For symlink-rotated paths (e.g. ``/opt/certs/current -> /opt/certs/v1``),
    adds the dedicated non-symlink rotation directory (``/opt/certs``) to
    :attr:`SandboxPolicy.credential_source_paths` so kernel profiles installed
    at launch (Seatbelt) also deny future replacement files (``/opt/certs/v2``).
    Returns ``(canonical_file, protected_boundary)``.
    """
    resolved_read_roots: list[Path] = []
    canonical = protect_credential_source(
        source, sandbox, cwd=cwd, _resolved_read_roots=resolved_read_roots
    )
    assert sandbox is not None and source.path is not None
    raw_path = Path(source.path).expanduser()
    rotation_root = _find_symlink_rotation_root(raw_path)
    if rotation_root is None:
        return canonical, canonical
    broad_roots = {
        *_BROAD_SYSTEM_ROOTS,
        Path.home().resolve(),
        Path(tempfile.gettempdir()).resolve(),
    }
    if rotation_root in broad_roots:
        raise ValueError(
            "rotating credential symlink must live inside a dedicated directory "
            f"outside broad system roots; got {str(rotation_root)!r}"
        )
    all_grants = (
        *(root.resolve() for root in sandbox.write_roots),
        *(allowed.resolve() for allowed in sandbox.write_files),
        *resolved_read_roots,
    )
    for grant in all_grants:
        if rotation_root.is_relative_to(grant) or grant.is_relative_to(rotation_root):
            raise ValueError(
                "rotating credential directory must stay outside sandbox grants: "
                f"directory {str(rotation_root)!r} conflicts with grant {str(grant)!r}"
            )
    if sandbox.credential_source_paths is None:
        sandbox.credential_source_paths = []
    if rotation_root not in sandbox.credential_source_paths:
        sandbox.credential_source_paths.append(rotation_root)
    return canonical, rotation_root


def protect_trust_anchor_source(ca_path: str, sandbox: SandboxPolicy | None) -> Path:
    """Validate an upstream CA file stays outside sandbox-writable paths."""
    if sandbox is None or not sandbox.active:
        raise ValueError("mTLS CA validation requires an active sandbox policy")
    if sandbox.backend_type not in _SPAWN_WRAP_BACKENDS:
        raise ValueError("mTLS CA validation requires a filesystem-confined sandbox")
    path = Path(ca_path).expanduser()
    if not path.is_absolute():
        raise ValueError("mTLS ca_file must use an absolute path")
    _assert_outside_writable_grants(path, sandbox, label="mTLS ca_file")
    return path.resolve()


def containment_prefix(root: str | Path) -> str:
    """
    Express *root* as a prefix for a containment test.

    The trailing separator is load-bearing: it is what stops a boundary at
    ``/data`` from admitting a sibling ``/database``, and — because the
    candidate is put in the same form — it lets the boundary path itself
    still match.

    Does NOT resolve: callers pass roots that are already canonical (grant
    roots are resolved when the policy is built), and re-resolving here
    would put a filesystem syscall in the agent's per-operation guard.

    :param root: Canonical absolute path, e.g. ``"/data"``.
    :returns: The same path with one trailing separator, e.g. ``"/data/"``.
    """
    text = str(root)
    return text if text.endswith(os.sep) else text + os.sep


def contained_realpath(candidate: str, prefix: str) -> str | None:
    """
    Fully resolve *candidate*, returning it only if it stays under *prefix*.

    Resolution happens BEFORE the comparison, so neither a ``..`` segment nor
    a symlink can aim the final path outside the boundary that admitted it.

    Deliberately ``os.path.realpath`` rather than ``Path.resolve()``: the
    pathlib form is a filesystem access performed through a path object built
    from unchecked input, so it acts on the path before this function can vet
    it. ``realpath`` normalizes the string first. (This is also the shape
    CodeQL's ``py/path-injection`` recognizes as safe — normalize, then test
    the prefix — so the guard is machine-checkable rather than a claim in a
    comment.)

    :param candidate: Path to resolve, e.g. ``"/data/../etc/passwd"``.
    :param prefix: Boundary from :func:`containment_prefix`.
    :returns: The resolved absolute path, or ``None`` when it escapes.
    """
    # Both sides carry a trailing separator for the comparison — that is what
    # keeps a boundary at "/data" from admitting "/database", and what lets the
    # boundary directory itself match. Stripped back off before returning so
    # callers get an ordinary path.
    probe = os.path.realpath(candidate)
    if not probe.endswith(os.sep):
        probe += os.sep
    if probe.startswith(prefix):
        resolved = probe.rstrip(os.sep) or os.sep
        if has_unresolved_symlink(resolved):
            return None
        return resolved
    return None


def has_unresolved_symlink(path: str) -> bool:
    """Return whether a resolved absolute path still contains a symlink."""
    current = path
    while True:
        if os.path.islink(current):
            return True
        parent = os.path.dirname(current)
        if parent == current:
            return False
        current = parent


@dataclass(frozen=True)
class ReachableRoot:
    """
    One path an environment's file tools are permitted to reach.

    Produced from runtime policy by :func:`reachable_roots` or from remote
    declarations by :func:`declared_filesystem_reach`. Both use the same
    grant assembly for enforcement and file-browsing metadata.

    :param path: Resolved absolute path of the grant, e.g.
        ``Path("/Users/corey/data")``.
    :param access: ``"write"`` when the grant admits reads and writes,
        ``"read"`` when it admits reads only.
    :param origin: Which declaration produced this grant — ``"cwd"``,
        ``"read_paths"``, ``"write_paths"``, or ``"write_files"``.
        ``"unconfined"`` marks the synthetic filesystem-root grant that
        :func:`omnigent.runner.environment_filesystem.resolve_browse_target`
        adds for an unconfined policy; it is never advertised or returned
        by :func:`reachable_roots`.
        Carried for display; enforcement uses :attr:`kind` and
        :attr:`access`.
    :param kind: ``"tree"`` when the grant covers the subtree rooted at
        :attr:`path`, ``"file"`` when it covers exactly that one path.
    """

    path: Path
    access: str
    origin: str
    kind: str

    @property
    def prefix(self) -> str:
        """
        This grant's boundary in comparison form — the single definition of
        "inside", shared by :meth:`contains` and by the callers that must
        inline the comparison (see :func:`contained_realpath`).

        :returns: :attr:`path` with a trailing separator, e.g. ``"/data/"``.
        """
        return containment_prefix(self.path)

    def contains(self, resolved: Path) -> bool:
        """
        Whether *resolved* falls inside this grant.

        :param resolved: Fully-resolved candidate path.
        :returns: ``True`` when the grant covers it.
        """
        probe = containment_prefix(resolved)
        if not probe.startswith(self.prefix):
            return False
        # A file grant covers exactly one path; equal prefix lengths means the
        # candidate IS that path rather than something notionally beneath it.
        return self.kind == "tree" or len(probe) == len(self.prefix)


def reachable_roots(cwd: Path, policy: SandboxPolicy) -> list[ReachableRoot]:
    """
    Enumerate the paths an environment's file tools may reach.

    Mirrors the grant vocabulary the sandbox backends already populate:
    *cwd* is always reachable for read and write; ``write_paths`` /
    ``write_files`` admit reads and writes of their target; ``read_paths``
    admits reads only. With no grants declared the result is *cwd* alone
    — the historical confinement, unchanged.

    This describes the FILE-TOOL boundary only. It is deliberately not
    widened when the policy is inactive: under ``sandbox.type: none`` the
    co-resident shell is unconfined, but ``sys_os_read`` and friends stay
    confined here on purpose. Callers that browse on a human's behalf
    should consult :func:`is_unconfined` separately rather than expecting
    this list to grow.

    :param cwd: The environment root.
    :param policy: Resolved sandbox policy carrying the declared grants.
    :returns: Grants in precedence order, cwd first. Never empty.
    """
    return _filesystem_reach_roots(
        cwd, policy.write_roots, policy.write_files, policy.read_roots or []
    )


def declared_filesystem_reach(cwd: Path, spec: OSEnvSpec) -> tuple[list[ReachableRoot], bool]:
    """Describe declared file grants without preparing a local sandbox.

    Remote metadata readers need neither sandbox binaries nor runtime mounts.
    Only an explicitly unconfined spec permits browsing beyond these grants.

    :returns: Declared reachable roots and whether the spec is unconfined.
    """
    sandbox = spec.sandbox
    if sandbox is None:
        return _filesystem_reach_roots(cwd, [], [], []), False
    return (
        _filesystem_reach_roots(
            cwd,
            [_resolve_grant_root(cwd, grant.path) for grant in sandbox.write_path_specs],
            [_resolve_grant_root(cwd, root) for root in sandbox.write_files or []],
            [_resolve_grant_root(cwd, root) for root in sandbox.read_paths or []],
        ),
        sandbox.type == "none",
    )


def _filesystem_reach_roots(
    cwd: Path,
    write_roots: Sequence[Path],
    write_files: Sequence[Path],
    read_roots: Sequence[Path],
) -> list[ReachableRoot]:
    # Resolving cwd is what makes the grants comparable to a resolved
    # candidate path. Callers pass a root that is already contained — see
    # `_session_workspace` / `compute_default_env_root`, which vet it against
    # the runner workspace before it ever reaches here.
    roots = [ReachableRoot(path=cwd.resolve(), access="write", origin="cwd", kind="tree")]
    roots += [
        ReachableRoot(path=root, access="write", origin="write_paths", kind="tree")
        for root in write_roots
    ]
    roots += [
        ReachableRoot(path=grant, access="write", origin="write_files", kind="file")
        for grant in write_files
    ]
    roots += [
        ReachableRoot(path=root, access="read", origin="read_paths", kind="tree")
        for root in read_roots
    ]
    return roots


def reach_payload(roots: Sequence[ReachableRoot], *, unconfined: bool) -> dict[str, object]:
    """
    JSON-ready description of what an environment's file browsing can reach.

    The single definition of this wire shape. Both producers use it — the
    runner when the agent is awake, and the server when it synthesizes the
    environment for a sleeping agent — so a browser cannot be told one thing
    by one and something else by the other.

    :param roots: Grants from :func:`reachable_roots`.
    :param unconfined: Result of :func:`is_unconfined`.
    :returns: ``{"unconfined": bool, "roots": [{"path", "access", "origin"}]}``.
    """
    return {
        "unconfined": unconfined,
        "roots": [
            {"path": str(root.path), "access": root.access, "origin": root.origin}
            for root in roots
        ],
    }


def is_unconfined(policy: SandboxPolicy) -> bool:
    """
    Whether the policy leaves the environment without OS-level confinement.

    ``True`` for ``sandbox.type: none``, where no bwrap / seatbelt wrap is
    applied and the environment's shell runs with the caller's own
    privileges. File *tools* remain confined to :func:`reachable_roots`
    regardless; this reports only that the process itself is not boxed in,
    which is what lets a human-facing browser show paths the shell could
    already read anyway.

    :param policy: Resolved sandbox policy.
    :returns: ``True`` when no sandbox backend is active.
    """
    return not policy.active


def activate_sandbox(policy: SandboxPolicy) -> None:
    if not policy.active:
        return
    if policy.tcp_egress and policy.tcp_egress_socket_path is None:
        raise ValueError("tcp_egress requires its parent broker before sandbox activation")
    _get_backend(policy.backend_type).activate(policy)


def _clone_policy_with(
    policy: SandboxPolicy,
    *,
    read_roots: list[Path] | None,
    write_roots: list[Path],
    write_files: list[Path],
    mask_scan_skip_roots: list[Path] | None = None,
) -> SandboxPolicy:
    """
    Build a new :class:`SandboxPolicy` with the supplied root/file
    lists, copying the rest of the fields from *policy* unchanged.

    The ``with_additional_*`` helpers only ever change one of the
    three list fields; centralising the clone keeps every field on
    :class:`SandboxPolicy` (including newer additions like
    ``env_passthrough``) automatically preserved across all three
    helpers without each one redeclaring every constructor arg.
    """
    return SandboxPolicy(
        copy_on_write_roots=list(policy.copy_on_write_roots)
        if policy.copy_on_write_roots
        else None,
        copy_on_write_namespace=policy.copy_on_write_namespace,
        backend_type=policy.backend_type,
        active=policy.active,
        docker_build=policy.docker_build,
        read_roots=read_roots,
        write_roots=write_roots,
        write_files=write_files,
        allow_network=policy.allow_network,
        cwd_allow_hidden=(
            list(policy.cwd_allow_hidden) if policy.cwd_allow_hidden is not None else None
        ),
        cwd_hidden_scan_max_entries=policy.cwd_hidden_scan_max_entries,
        cwd_hidden_scan_overflow=policy.cwd_hidden_scan_overflow,
        cwd_hidden_scan_recursive=policy.cwd_hidden_scan_recursive,
        mask_paths=(list(policy.mask_paths) if policy.mask_paths is not None else None),
        env_passthrough=(
            list(policy.env_passthrough) if policy.env_passthrough is not None else None
        ),
        spawn_env_allowlist=(
            list(policy.spawn_env_allowlist) if policy.spawn_env_allowlist is not None else None
        ),
        bind_host_proc=policy.bind_host_proc,
        egress_relay_port=policy.egress_relay_port,
        egress_socket_path=policy.egress_socket_path,
        git_ssh_socket_path=policy.git_ssh_socket_path,
        tcp_egress_socket_path=policy.tcp_egress_socket_path,
        tcp_egress_hosts_path=policy.tcp_egress_hosts_path,
        tcp_egress_loopback_bindings=(
            list(policy.tcp_egress_loopback_bindings)
            if policy.tcp_egress_loopback_bindings is not None
            else None
        ),
        deny_unix_socket_paths=(
            list(policy.deny_unix_socket_paths)
            if policy.deny_unix_socket_paths is not None
            else None
        ),
        credential_source_paths=(
            list(policy.credential_source_paths)
            if policy.credential_source_paths is not None
            else None
        ),
        # Preserve the credential-proxy policy across clones: the
        # ``with_additional_*`` helpers run before the parent reads it in
        # ``_start_locked``, so dropping it here would silently disable
        # the feature.
        credential_proxy=policy.credential_proxy,
        git_ssh=policy.git_ssh,
        tcp_egress=policy.tcp_egress,
        # Preserve (or, when a helper is extending it, override) the set
        # of framework write roots excluded from the mask scan. ``None``
        # from a caller means "keep whatever the source policy carried".
        mask_scan_skip_roots=(
            list(mask_scan_skip_roots)
            if mask_scan_skip_roots is not None
            else (
                list(policy.mask_scan_skip_roots)
                if policy.mask_scan_skip_roots is not None
                else None
            )
        ),
        read_only_paths=list(policy.read_only_paths) if policy.read_only_paths else None,
        workspace_pin=policy.workspace_pin,
    )


def with_additional_write_roots(
    policy: SandboxPolicy,
    extra_roots: Sequence[Path],
) -> SandboxPolicy:
    write_roots = list(policy.write_roots)
    skip_roots = (
        list(policy.mask_scan_skip_roots) if policy.mask_scan_skip_roots is not None else []
    )
    for root in extra_roots:
        resolved = root.resolve(strict=False)
        if all(existing != resolved for existing in write_roots):
            write_roots.append(resolved)
        # Framework-added write roots hold the sandbox's own runtime
        # scaffolding (scratch tmpdir with the egress ``.egress.sock``, CA
        # bundle, credential-proxy files, harness state dirs), never
        # pre-existing user secrets. Record them so the dotfile mask scan
        # skips them — otherwise the scan hides ``.egress.sock`` and the
        # egress relay's connection is reset.
        if all(existing != resolved for existing in skip_roots):
            skip_roots.append(resolved)
    return _clone_policy_with(
        policy,
        read_roots=list(policy.read_roots) if policy.read_roots is not None else None,
        write_roots=write_roots,
        write_files=list(policy.write_files),
        mask_scan_skip_roots=skip_roots,
    )


def _restore_broker_socket_roots(policy: SandboxPolicy) -> SandboxPolicy:
    roots = [
        Path(path).parent
        for path in (
            policy.egress_socket_path,
            policy.git_ssh_socket_path,
            policy.tcp_egress_socket_path,
        )
        if path is not None
    ]
    return with_additional_write_roots(policy, roots) if roots else policy


def with_additional_read_roots(
    policy: SandboxPolicy,
    extra_roots: Sequence[Path],
) -> SandboxPolicy:
    # ``read_roots=None`` means "no spec-supplied grants" for deny-default
    # backends (darwin_seatbelt, linux_bwrap). Treat it as an empty list so
    # caller-supplied extra roots (e.g. the pi node_modules dir granted by
    # _try_sandbox_pi) are not silently dropped when the spec declares no
    # read_paths. Do NOT short-circuit: the caller is explicitly widening the
    # policy, so we must honour it even when the spec itself has no grants.
    read_roots = list(policy.read_roots) if policy.read_roots is not None else []
    for root in extra_roots:
        resolved = root.resolve(strict=False)
        if all(existing != resolved for existing in read_roots):
            read_roots.append(resolved)

    return _clone_policy_with(
        policy,
        read_roots=read_roots,
        write_roots=list(policy.write_roots),
        write_files=list(policy.write_files),
    )


def with_additional_write_files(
    policy: SandboxPolicy,
    extra_files: Sequence[Path],
) -> SandboxPolicy:
    write_files = list(policy.write_files)
    for path in extra_files:
        resolved = path.resolve(strict=False)
        if all(existing != resolved for existing in write_files):
            write_files.append(resolved)
    return _clone_policy_with(
        policy,
        read_roots=list(policy.read_roots) if policy.read_roots is not None else None,
        write_roots=list(policy.write_roots),
        write_files=write_files,
    )


def with_read_only_paths(policy: SandboxPolicy, paths: Sequence[Path]) -> SandboxPolicy:
    """Return a copy of *policy* that re-binds *paths* read-only over its write grants.

    Only the bwrap and seatbelt backends apply them; each path should exist.
    """
    existing = list(policy.read_only_paths or [])
    for path in paths:
        resolved = path.resolve(strict=False)
        if resolved not in existing:
            existing.append(resolved)
    return replace(policy, read_only_paths=existing)


def with_spawn_env_allowlist(
    policy: SandboxPolicy,
    names: Sequence[str] | None,
) -> SandboxPolicy:
    """
    Return a copy of *policy* with :attr:`SandboxPolicy.spawn_env_allowlist`
    set to *names*, so :func:`run_launcher` prunes its inherited
    environment to exactly that set before exec-ing the target.

    :param policy: The resolved policy to augment. Returned unchanged
        (same object) when *names* is ``None``.
    :param names: The environment-variable names the spawning executor
        deliberately passes in the launcher subprocess's ``env=``,
        e.g. ``[*clean_env, "PI_CODING_AGENT_DIR"]``. Deduplicated and
        sorted for a deterministic wire encoding.
    :returns: The augmented policy copy, or *policy* when *names* is
        ``None``.
    """
    if names is None:
        return policy
    return replace(policy, spawn_env_allowlist=sorted(set(names)))


def with_denied_unix_sockets(
    policy: SandboxPolicy,
    sockets: Sequence[Path],
) -> SandboxPolicy:
    """
    Return *policy* extended with AF_UNIX sockets the helper may not
    ``connect(2)`` to.

    See :attr:`SandboxPolicy.deny_unix_socket_paths`. Paths are resolved
    (non-strict, sockets may not exist yet at policy-build time) and
    de-duplicated. Called before the egress proxy is wired up, so the
    egress relay fields are still unset and preserved as-is.

    :param policy: The base policy to extend.
    :param sockets: Absolute (or resolvable) AF_UNIX socket paths to deny.
    :returns: A new :class:`SandboxPolicy` carrying the merged deny list.
    """
    denied = list(policy.deny_unix_socket_paths) if policy.deny_unix_socket_paths else []
    for sock in sockets:
        resolved = Path(sock).resolve(strict=False)
        if all(existing != resolved for existing in denied):
            denied.append(resolved)
    return replace(policy, deny_unix_socket_paths=denied)


def _prune_environ_to_spawn_allowlist(sandbox: SandboxPolicy) -> None:
    """
    Drop every variable not named in
    :attr:`SandboxPolicy.spawn_env_allowlist` from ``os.environ``.

    Defense in depth against host-env leakage: the spawning executor
    already passes a filtered ``env=`` to the launcher subprocess, so on
    the normal path this is a no-op — it only bites when a spawn site
    regresses to inheriting the full host environment. It runs before
    the spawn-time re-exec, so the wrap (``bwrap`` / ``sandbox-exec``)
    and the in-sandbox ``subprocess.run`` both inherit only the pruned
    set. ``--clearenv`` + ``--setenv`` on the bwrap argv was rejected
    for this purpose: argv values are world-readable via
    ``/proc/<pid>/cmdline``, the same channel that got
    ``egress_auth_token`` removed (see the class docstring).

    :param sandbox: The decoded launcher policy. No-op when its
        ``spawn_env_allowlist`` is ``None``. The internal launcher
        markers (:data:`_SANDBOX_STRACE_ENV`,
        :data:`_LAUNCHER_PRIVATE_TMPDIR_ENV`) are always retained —
        dropping the tmpdir marker would make the in-wrap pass mint a
        second scratch dir the profile never granted.
    """
    if sandbox.spawn_env_allowlist is None:
        return
    allowed = set(sandbox.spawn_env_allowlist) | {
        _SANDBOX_STRACE_ENV,
        _LAUNCHER_PRIVATE_TMPDIR_ENV,
    }
    for name in list(os.environ):
        if name not in allowed:
            del os.environ[name]


def create_private_tmpdir() -> Path:
    return Path(tempfile.mkdtemp(prefix="omnigent-osenv-"))


PRIVATE_HARNESS_HOME_ENV_VAR = "OMNIGENT_PRIVATE_HARNESS_HOME"


def private_harness_home_enabled() -> bool:
    """Whether sandboxed CLI harnesses get a private copy of their state dir.

    Granting a CLI's real state dir (``~/.qwen``, ``~/.kimi-code``, Goose's
    config and data dirs) as a write root lets steered content in the sandbox
    rewrite the owner's host CLI config, hooks or binaries, which run unsandboxed
    later. ``OMNIGENT_PRIVATE_HARNESS_HOME=1`` grants a private
    directory seeded with copies of the provider and auth files instead.
    Off by default until each harness is verified with its real CLI.
    """
    return os.environ.get(PRIVATE_HARNESS_HOME_ENV_VAR) == "1"


def create_private_harness_home(owner: object) -> Path:
    """A private directory for one harness instance, removed when *owner* is collected."""
    # Resolved: bwrap binds write roots at their resolved path, so an unresolved home under a
    # symlinked TMPDIR would not exist inside the jail.
    home = create_private_tmpdir().resolve()
    weakref.finalize(owner, shutil.rmtree, home, True)
    return home


def _unseedable_nested_entries(directory: str, names: list[str]) -> list[str]:
    """The entries of a copied directory to leave out: links, special files and unreadable ones.

    Links are never followed. A FIFO, socket or device, or an entry the owner cannot read,
    is skipped with a warning, as the CLI itself only fails to load that one entry.
    """
    skipped: list[str] = []
    for name in names:
        path = os.path.join(directory, name)
        try:
            mode = os.lstat(path).st_mode
        except OSError as exc:
            logger.warning(
                "Skipping private harness state %s: it cannot be inspected: %s", path, exc
            )
            skipped.append(name)
            continue
        if stat.S_ISLNK(mode):
            skipped.append(name)
        elif stat.S_ISDIR(mode):
            if not os.access(path, os.R_OK | os.X_OK):
                logger.warning(
                    "Skipping private harness state %s: the directory is not readable", path
                )
                skipped.append(name)
        elif not stat.S_ISREG(mode):
            logger.warning(
                "Skipping private harness state %s: not a regular file or directory", path
            )
            skipped.append(name)
        elif not os.access(path, os.R_OK):
            logger.warning("Skipping private harness state %s: the file is not readable", path)
            skipped.append(name)
    return skipped


def _confined_symlink_target(link: Path, source: Path, *, directory: bool) -> Path | None:
    """The target of named link *link* if it may be seeded, else ``None``.

    Anyone who can write the state dir can plant a link there, so a target is
    seeded only if it is under the state dir: a regular file, or, for a
    directory-typed name, a directory. Anything else (``/``, ``~/.ssh/id_rsa``,
    a device) would widen what the jail can read.
    """
    target = link.resolve(strict=True)
    state_dir = source.resolve()
    if target == state_dir or not target.is_relative_to(state_dir):
        allowed = False
    elif target.is_file():
        allowed = True
    else:
        allowed = directory and target.is_dir()
    if not allowed:
        logger.warning(
            "Skipping private harness state %s: symlink target %s is not a regular file, "
            "or a directory-typed entry's directory, under the harness state dir",
            link,
            target,
        )
        return None
    return target


class PrivateHarnessSeedError(OSError):
    """A required auth entry of the owner's CLI state could not be copied into the private home."""


def _seed_one(source: Path, dest: Path, name: str, *, directory: bool) -> bool:
    """Copy one named entry; ``False`` when it is absent, refused, dangling or unreadable.

    Those cases are logged and skipped, so a stale link or a file the owner cannot read
    does not stop the start.

    :raises OSError: the copy of a readable entry failed.
    """
    src = source / name
    is_link = False
    try:
        is_link = src.is_symlink()
        if is_link:
            target = _confined_symlink_target(src, source, directory=directory)
            if target is None:
                return False
            src = target
        is_dir, is_file = src.is_dir(), src.is_file()
    except (OSError, RuntimeError) as exc:
        reason = "its link does not resolve" if is_link else "it cannot be inspected"
        logger.warning("Skipping private harness state %s: %s: %s", source / name, reason, exc)
        return False
    if is_dir:
        if not os.access(src, os.R_OK | os.X_OK):
            logger.warning("Skipping private harness state %s: the directory is not readable", src)
            return False
        shutil.copytree(src, dest / name, ignore=_unseedable_nested_entries, dirs_exist_ok=True)
        return True
    if is_file:
        if not os.access(src, os.R_OK):
            logger.warning("Skipping private harness state %s: the file is not readable", src)
            return False
        shutil.copy2(src, dest / name)
        return True
    return False


def _unsearchable_state_dir(source: Path) -> bool:
    """Whether *source* exists but its entries cannot be looked up, as with a mode-000 dir."""
    try:
        return source.is_dir() and not os.access(source, os.X_OK)
    except OSError:
        return True


def _seed_entries(
    source: Path,
    dest: Path,
    names: Sequence[str],
    directory_names: Sequence[str],
    required: Sequence[str],
) -> list[str]:
    """Seed each named entry; the names that were copied.

    A required entry whose copy fails fails the whole seed, so the CLI does not start on
    a partial home. A required entry that is absent, dangling, refused or unreadable is
    skipped with a warning like any other, since the CLI then reports its own missing login.
    """
    seeded: list[str] = []
    for name in names:
        try:
            if _seed_one(source, dest, name, directory=name in directory_names):
                seeded.append(name)
        except (OSError, RuntimeError) as exc:
            if name in required:
                raise PrivateHarnessSeedError(
                    f"Could not seed required {source / name}: {exc}"
                ) from exc
            logger.warning("Could not seed private harness state %s: %s", source / name, exc)
    return seeded


def seed_private_harness_state(
    source: Path,
    dest: Path,
    names: Sequence[str],
    directory_names: Sequence[str] = (),
    required: Sequence[str] = (),
) -> None:
    """Copy the named regular files and directories of *source* into *dest*.

    Copies, never links, so nothing written through *dest* reaches the owner's
    real state dir. A named entry that is a symlink (as dotfile managers make)
    is copied from its target only within the bounds of
    ``_confined_symlink_target``; *directory_names* are the names whose link may
    point at a directory. Symlinks nested inside a copied directory are skipped.
    Missing, dangling, refused or unreadable entries, and special or unreadable entries
    inside a copied directory, are logged and skipped; a state dir the owner cannot
    search seeds nothing. A failed copy of a readable *required* entry raises
    :class:`PrivateHarnessSeedError`.
    """
    dest.mkdir(parents=True, exist_ok=True)
    if _unsearchable_state_dir(source):
        logger.warning(
            "Skipping private harness state %s: the state dir cannot be searched", source
        )
        seeded = []
    else:
        seeded = _seed_entries(source, dest, names, directory_names, required)
    skipped = sorted(set(names) - set(seeded))
    logger.info(
        "Private harness home %s seeded from %s: %s; not seeded: %s",
        dest,
        source,
        ", ".join(seeded) or "nothing",
        ", ".join(skipped) or "nothing",
    )


def seed_private_harness_state_except(
    source: Path, dest: Path, excluded: Sequence[str], required: Sequence[str] = ()
) -> None:
    """Copy every entry of *source* into *dest* except the *excluded* names.

    For CLIs that keep user MCP servers, plugins, skills and trust records next to
    their auth files: seeding a fixed list loses them, while the excluded names are
    the ones that must stay out (binaries, session stores, logs). Copies follow the
    same link bounds as :func:`seed_private_harness_state`. A state dir that exists
    but cannot be listed is logged and seeded with nothing, like any other unreadable entry.
    """
    try:
        names = sorted(entry.name for entry in source.iterdir() if entry.name not in excluded)
    except FileNotFoundError:
        names = []
    except OSError as exc:
        logger.warning("Could not list private harness state %s: %s", source, exc)
        names = []
    seed_private_harness_state(source, dest, names, directory_names=names, required=required)


# A token file larger than this is not written back; MCP token stores are a few KB.
_TOKEN_WRITE_BACK_MAX_BYTES = 1 << 20


class _ChangedMeanwhile(OSError):
    """The file changed between the read and the replacement, so nothing was written."""


def _replace_owner_file(owner_file: Path, data: bytes, expected: bytes | None = None) -> None:
    """Atomically replace a regular file, keeping its mode.

    With *expected*, the file is re-read just before the rename and left alone if a
    writer changed it since it was read, so a save in that window is not lost.
    """
    mode = stat.S_IMODE(os.lstat(owner_file).st_mode)
    fd, tmp = tempfile.mkstemp(dir=owner_file.parent, prefix=f".{owner_file.name}.")
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
        os.chmod(tmp, mode)
        if expected is not None and _read_regular_bytes(owner_file) != expected:
            raise _ChangedMeanwhile(f"{owner_file} changed while it was being merged")
        os.replace(tmp, owner_file)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


def snapshot_private_files(home: Path, names: Sequence[str]) -> dict[str, bytes]:
    """The bytes of each named regular file in a just-seeded private *home*.

    The write-back base: a file the CLI changes in the private home is written
    back only where the owner's copy still matches this snapshot.

    :param home: The private home, e.g. ``/tmp/omnigent-osenv-x``.
    :param names: Paths relative to *home*, e.g. ``["oauth_creds.json"]``.
    :returns: ``{name: bytes}`` for the names that are small regular files.
    """
    seeded: dict[str, bytes] = {}
    for name in names:
        try:
            info = os.lstat(home / name)
            if stat.S_ISREG(info.st_mode) and info.st_size <= _TOKEN_WRITE_BACK_MAX_BYTES:
                seeded[name] = (home / name).read_bytes()
        except OSError:
            continue
    return seeded


def _read_regular_bytes(path: Path) -> bytes | None:
    try:
        info = os.lstat(path)
        if not stat.S_ISREG(info.st_mode) or info.st_size > _TOKEN_WRITE_BACK_MAX_BYTES:
            return None
        return path.read_bytes()
    except OSError:
        return None


_O_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_PRIVATE_DIR_FD_SUPPORTED = (
    {os.open, os.mkdir, os.stat, os.unlink, os.rename} <= os.supports_dir_fd
    and hasattr(os, "O_NOFOLLOW")
    and hasattr(os, "O_DIRECTORY")
)


class _OutsidePrivateHome(OSError):
    """A private-home name leads out of the private home, so nothing was written."""


@contextlib.contextmanager
def _private_entry(
    private_home: Path, name: str, *, create: bool = False
) -> Iterator[tuple[int | None, str]]:
    """Where *name* in *private_home* may be changed, as ``(dir_fd, entry)`` for ``os`` calls.

    The jail can swap any entry under *private_home* for a link at any moment, so a
    checked path cannot be trusted at the next call. Each parent directory is opened
    relative to the last with ``O_NOFOLLOW`` (made with *create*) and *entry* is the
    final component relative to that descriptor. Without directory-relative
    calls, ``dir_fd`` is ``None``, *entry* the full path, and only the resolved-parent
    check holds.

    :raises OSError: When *name* or its parent leads outside *private_home*, or a
        parent is missing (without *create*), a link or not a directory.
    """
    parts = Path(name).parts
    if not parts or Path(name).is_absolute() or ".." in parts:
        raise _OutsidePrivateHome(f"{name!r} is not a path inside {private_home}")
    parent = (private_home / name).parent
    if not parent.resolve().is_relative_to(private_home.resolve()):
        raise _OutsidePrivateHome(f"{parent} resolves outside {private_home}")
    if not _PRIVATE_DIR_FD_SUPPORTED:
        if create:
            parent.mkdir(parents=True, exist_ok=True)
        yield None, str(private_home / name)
        return
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open(private_home, flags)
    try:
        for part in parts[:-1]:
            if create:
                with contextlib.suppress(FileExistsError):
                    os.mkdir(part, 0o700, dir_fd=fd)
            next_fd = os.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = next_fd
        yield fd, parts[-1]
    finally:
        os.close(fd)


def _read_regular_entry(dir_fd: int | None, entry: str) -> bytes | None:
    """Like :func:`_read_regular_bytes` for an :func:`_private_entry` entry, not following it."""
    try:
        fd = os.open(
            entry, os.O_RDONLY | _O_NOFOLLOW | getattr(os, "O_NONBLOCK", 0), dir_fd=dir_fd
        )
    except OSError:
        return None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_size > _TOKEN_WRITE_BACK_MAX_BYTES:
            return None
        with os.fdopen(fd, "rb", closefd=False) as handle:
            return handle.read()
    except OSError:
        return None
    finally:
        os.close(fd)


def _write_new_entry(dir_fd: int | None, entry: str, data: bytes, mode: int) -> None:
    """Create *entry* holding *data* with *mode*; fails on any existing entry, a link included."""
    fd = os.open(entry, os.O_WRONLY | os.O_CREAT | os.O_EXCL | _O_NOFOLLOW, 0o600, dir_fd=dir_fd)
    try:
        with os.fdopen(fd, "wb") as handle:
            if hasattr(os, "fchmod"):
                os.fchmod(handle.fileno(), mode)
            handle.write(data)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(entry, dir_fd=dir_fd)
        raise


def _create_private_file(private_home: Path, name: str, data: bytes) -> bool:
    """Create *name* in *private_home* holding *data*, mode 0600.

    :returns: ``False``, writing nothing, when something already has that name.
    """
    with _private_entry(private_home, name, create=True) as (dir_fd, entry):
        try:
            _write_new_entry(dir_fd, entry, data, 0o600)
        except FileExistsError:
            return False
    return True


def _unlink_private_file(private_home: Path, name: str) -> None:
    with _private_entry(private_home, name) as (dir_fd, entry):
        os.unlink(entry, dir_fd=dir_fd)


def _replace_private_file(private_home: Path, name: str, data: bytes, expected: bytes) -> None:
    """Replace *name* in *private_home* by renaming a new file in its directory over it.

    Keeps its mode, and is left alone if it no longer holds *expected* just before the
    rename, as :func:`_replace_owner_file`.
    """
    with _private_entry(private_home, name) as (dir_fd, entry):
        mode = stat.S_IMODE(os.stat(entry, dir_fd=dir_fd, follow_symlinks=False).st_mode)
        temporary = os.path.join(
            os.path.dirname(entry), f".{os.path.basename(entry)}.{os.urandom(6).hex()}"
        )
        _write_new_entry(dir_fd, temporary, data, mode)
        try:
            if _read_regular_entry(dir_fd, entry) != expected:
                raise _ChangedMeanwhile(
                    f"{name} in {private_home} changed while it was being merged"
                )
            os.replace(temporary, entry, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(temporary, dir_fd=dir_fd)
            raise


def _older(candidate: object, current: object) -> bool:
    """Whether *candidate* carries an ``updatedAt`` older than *current*'s."""
    if not isinstance(candidate, dict) or not isinstance(current, dict):
        return False
    new, old = candidate.get("updatedAt"), current.get("updatedAt")
    return isinstance(new, (int, float)) and isinstance(old, (int, float)) and new < old


def _login_name() -> str:
    """The user name qwen puts in its key: the account's, as Node's ``os.userInfo()``."""
    try:
        import pwd  # noqa: FlagLocalImports

        return pwd.getpwuid(os.getuid()).pw_name
    except (ImportError, KeyError, OSError):
        return os.environ.get("USER") or "unknown"


class QwenEncryptedTokens:
    """qwen's ``mcp-oauth-tokens-v2.json``: a JSON object of servers, AES-256-GCM encrypted.

    The key is ``scrypt("qwen-code-oauth", "<hostname>-<user>-qwen-code")``, as qwen's
    file token storage derives it, and the file is ``iv:tag:ciphertext`` in hex. The
    sandboxed CLI runs as the same user on the same host, so both copies share the key.
    """

    def __init__(self) -> None:
        salt = f"{socket.gethostname()}-{_login_name()}-qwen-code".encode()
        self._key = hashlib.scrypt(b"qwen-code-oauth", salt=salt, n=16384, r=8, p=1, dklen=32)

    def decode(self, data: bytes) -> bytes | None:
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM  # noqa: FlagLocalImports

        try:
            iv, tag, ciphertext = (
                bytes.fromhex(part) for part in data.decode().strip().split(":")
            )
            return AESGCM(self._key).decrypt(iv, ciphertext + tag, None)
        except Exception:  # noqa: BLE001 — anything unreadable is left alone
            return None

    def encode(self, plain: bytes) -> bytes:
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM  # noqa: FlagLocalImports

        iv = os.urandom(16)
        sealed = AESGCM(self._key).encrypt(iv, plain, None)
        return f"{iv.hex()}:{sealed[-16:].hex()}:{sealed[:-16].hex()}".encode()


# The fields a token refresh changes. Only these travel from a private home back to the
# owner's files, so content steered inside the sandbox cannot change anything else the
# host CLI reads, such as a server URL or client id.
_TOKEN_FIELDS = frozenset(
    {
        "access_token",
        "accessToken",
        "refresh_token",
        "refreshToken",
        "expiry_date",
        "expires_at",
        "expiresAt",
        "expires_in",
        "expiresIn",
        "updatedAt",
    }
)
_TOKEN_VALUE_MAX_CHARS = 16384


def _is_token_value(value: object) -> bool:
    """A non-empty string or a positive number: an empty token is a revocation, not a refresh."""
    if isinstance(value, bool):
        return False
    if isinstance(value, str):
        return 0 < len(value) <= _TOKEN_VALUE_MAX_CHARS
    return isinstance(value, (int, float)) and value > 0


def _overlay_tokens(owner: object, private: object) -> object:
    """*owner* with the token fields *private* changed, recursing into objects both have."""
    if not isinstance(owner, dict) or not isinstance(private, dict):
        return owner
    result = dict(owner)
    for name, value in private.items():
        if name in _TOKEN_FIELDS:
            if _is_token_value(value):
                result[name] = value
        elif isinstance(owner.get(name), dict):
            result[name] = _overlay_tokens(owner[name], value)
    return result


# The fields that say which OAuth client and server a stored token belongs to. A refresh
# token only works with the client it was issued to, so a token that travels back to the
# owner's file must come from an entry with the same identity, not just the same name.
_IDENTITY_FIELDS = ("serverName", "clientId", "tokenUrl", "mcpServerUrl")


def _same_server(owner: object, rotated: object) -> bool:
    """Whether two server entries name the same OAuth client and server (non-objects: always)."""
    if not isinstance(owner, dict) or not isinstance(rotated, dict):
        return True
    return all(owner.get(field) == rotated.get(field) for field in _IDENTITY_FIELDS)


def _is_revoked_login(data: bytes) -> bool:
    """A login file a failed refresh emptied (kimi writes ``refresh_token: ""``)."""
    try:
        login = json.loads(data)
    except ValueError:
        return False
    return isinstance(login, dict) and login.get("refresh_token") == ""


def _keep_dropped_entries(private: bytes, base: bytes, key: str | None) -> bytes:
    """*private* plus each entry of *base* it no longer has, as a write-back base.

    Keeps a dropped entry in the base, so a later refresh can still restore it from an
    owner copy another session rotated.
    """
    try:
        private_json, base_json = json.loads(private), json.loads(base)
    except ValueError:
        return private
    if isinstance(private_json, dict) and isinstance(base_json, dict):
        missing = {name: value for name, value in base_json.items() if name not in private_json}
        return json.dumps({**private_json, **missing}, indent=2).encode() if missing else private
    if key is not None and isinstance(private_json, list) and isinstance(base_json, list):
        present = {entry.get(key) for entry in private_json if isinstance(entry, dict)}
        dropped = [
            entry
            for entry in base_json
            if isinstance(entry, dict)
            and isinstance(entry.get(key), str)
            and entry[key] not in present
        ]
        return json.dumps(private_json + dropped, indent=2).encode() if dropped else private
    return private


def _merge_rotated_entries(
    owner: bytes,
    seeded: bytes,
    private: bytes,
    key: str | None,
    *,
    restore_missing: bool = False,
    tokens_only: bool = False,
) -> bytes | None:
    """The owner's JSON with each entry the CLI rotated and the owner left alone.

    *key* names the field a JSON list's objects are matched on (qwen's
    ``serverName``); a JSON object is matched on its keys. An entry is taken only
    when it changed since the seed, the side it lands on did not, and it is not
    older by ``updatedAt``. With *restore_missing*, an entry the seed had that the
    receiving side lost (a failed refresh deletes it) comes back when the other side
    changed it since the seed; otherwise entries are never added or removed. With
    *tokens_only*, a taken entry contributes only its token fields (see
    :func:`_overlay_tokens`). ``None`` when a side is not JSON of the same shape.
    """
    try:
        owner_json, seeded_json, private_json = (
            json.loads(data) for data in (owner, seeded, private)
        )
    except ValueError:
        return None

    def take(current: object, rotated: object, field: str | None = None) -> object:
        if not tokens_only:
            return rotated
        # In a JSON object matched on its keys, a key may itself be a token field
        # (oauth_creds.json's refresh_token).
        if field in _TOKEN_FIELDS:
            return rotated if _is_token_value(rotated) else current
        return _overlay_tokens(current, rotated)

    if all(isinstance(value, dict) for value in (owner_json, seeded_json, private_json)):
        merged_object = {
            name: take(value, private_json[name], name)
            if name in private_json
            and private_json[name] != seeded_json.get(name)
            and value == seeded_json.get(name)
            and not _older(private_json[name], value)
            and (not tokens_only or _same_server(value, private_json[name]))
            else value
            for name, value in owner_json.items()
        }
        if restore_missing:
            for name, value in private_json.items():
                if name not in owner_json and name in seeded_json and value != seeded_json[name]:
                    merged_object[name] = value
        merged: object = merged_object
    elif key is not None and all(
        isinstance(value, list) for value in (owner_json, seeded_json, private_json)
    ):

        def by_key(entries: list[object]) -> dict[str, object]:
            return {
                entry[key]: entry
                for entry in entries
                if isinstance(entry, dict) and isinstance(entry.get(key), str)
            }

        seeded_entries, private_entries = by_key(seeded_json), by_key(private_json)
        merged_entries: list[object] = []
        for entry in owner_json:
            name = entry.get(key) if isinstance(entry, dict) else None
            rotated = private_entries.get(name) if isinstance(name, str) else None
            base = seeded_entries.get(name) if isinstance(name, str) else None
            if (
                rotated is not None
                and rotated != base
                and entry == base
                and not _older(rotated, entry)
                and (not tokens_only or _same_server(entry, rotated))
            ):
                merged_entries.append(take(entry, rotated))
            else:
                merged_entries.append(entry)
        if restore_missing:
            present = set(by_key(owner_json))
            merged_entries.extend(
                entry
                for name, entry in private_entries.items()
                if name not in present and name in seeded_entries and entry != seeded_entries[name]
            )
        merged = merged_entries
    else:
        return None
    return json.dumps(merged, indent=2).encode() if merged != owner_json else owner


def _three_way(
    name: str,
    base: bytes,
    source: bytes,
    destination: bytes,
    merge_keys: Mapping[str, str | None],
    codecs: Mapping[str, QwenEncryptedTokens],
    *,
    restore_missing: bool = False,
    tokens_only: bool = False,
) -> bytes | None:
    """*destination* updated with what *source* changed since *base*, or ``None`` to leave it.

    A file named in *merge_keys* is merged entry by entry: an entry *source* changed is
    taken only where *destination*'s still equals *base*'s and is not newer. Any other
    file is taken whole while *destination* still equals *base*. An encrypted file in
    *codecs* is compared, merged and re-encrypted as plaintext. With *tokens_only* (the
    write-back to the owner), only token fields of entries *destination* already has
    change, and a file that is not a JSON object is left alone.
    """
    codec = codecs.get(name)
    if codec is not None:
        plain = [codec.decode(data) for data in (base, source, destination)]
        if any(part is None for part in plain):
            logger.info("Not syncing %s: a copy could not be decrypted", name)
            return None
        base_plain, source_plain, destination_plain = (cast(bytes, part) for part in plain)
        if source_plain == base_plain:
            return None
        merged = _merge_rotated_entries(
            destination_plain,
            base_plain,
            source_plain,
            merge_keys.get(name),
            restore_missing=restore_missing,
            tokens_only=tokens_only,
        )
        if merged is None or merged == destination_plain:
            return None if merged is None else destination
        return codec.encode(merged)
    if name in merge_keys:
        merged = _merge_rotated_entries(
            destination,
            base,
            source,
            merge_keys[name],
            restore_missing=restore_missing,
            tokens_only=tokens_only,
        )
        if merged is None:
            logger.info("Not syncing %s: a copy is not JSON of the expected shape", name)
        return merged
    if destination != base:
        logger.info("Not syncing %s: both copies changed since the seed", name)
        return None
    if tokens_only:
        try:
            owner_login, private_login = json.loads(destination), json.loads(source)
        except ValueError:
            logger.info("Not syncing %s: a copy is not valid JSON", name)
            return None
        if not isinstance(owner_login, dict):
            logger.info("Not syncing %s: not a JSON object", name)
            return None
        updated = _overlay_tokens(owner_login, private_login)
        if updated == owner_login:
            return destination
        return source if updated == private_login else json.dumps(updated, indent=2).encode()
    if name.endswith(".json"):
        try:
            json.loads(source)
        except ValueError:
            logger.info("Not syncing %s: the changed copy is not valid JSON", name)
            return None
    return source


def write_back_rotated_files(
    private_home: Path,
    owner_home: Path,
    seeded: dict[str, bytes],
    merge_keys: Mapping[str, str | None] = {},
    codecs: Mapping[str, QwenEncryptedTokens] = {},
) -> None:
    """Copy files a CLI rotated in its private home back to the owner's home.

    Three-way against the copy *seeded* at launch (see :func:`_three_way`), so a newer
    owner copy is never reverted. Only token fields of entries the owner's file already
    has are written (see :func:`_overlay_tokens`): what the sandbox changed anywhere
    else stays in the private home. Only existing, unlinked owner files are written,
    each re-read just before the rename, and *seeded* is updated to the private copy,
    keeping entries it dropped so a later refresh can restore them.
    """
    for name, base in list(seeded.items()):
        private = _read_regular_bytes(private_home / name)
        owner_file = owner_home / name
        if private is None or private == base:
            continue
        try:
            if owner_file.is_symlink():
                logger.info("Not writing %s back: the owner's file is a symbolic link", owner_file)
                continue
            owner = _read_regular_bytes(owner_file)
            if owner is None:
                continue
            data = _three_way(name, base, private, owner, merge_keys, codecs, tokens_only=True)
            if data is None:
                continue
            if data != owner:
                _replace_owner_file(owner_file, data, expected=owner)
                logger.info("Wrote rotated %s back to %s", name, owner_file)
            seeded[name] = _write_back_base(name, private, base, data, merge_keys, codecs)
        except OSError as exc:
            logger.warning("Could not write %s back to %s: %s", name, owner_file, exc)


def _write_back_base(
    name: str,
    private: bytes,
    base: bytes,
    written: bytes,
    merge_keys: Mapping[str, str | None],
    codecs: Mapping[str, QwenEncryptedTokens],
) -> bytes:
    """The new base after a write-back: *private*, keeping entries it dropped from *base*.

    A whole login file's base is what the owner's file now holds (*written*), since only
    its token fields were taken.
    """
    if name not in merge_keys:
        return written
    codec = codecs.get(name)
    if codec is None:
        return _keep_dropped_entries(private, base, merge_keys[name])
    private_plain, base_plain = codec.decode(private), codec.decode(base)
    if private_plain is None or base_plain is None:
        return private
    kept = _keep_dropped_entries(private_plain, base_plain, merge_keys[name])
    return private if kept == private_plain else codec.encode(kept)


# How often a running CLI syncs logins with the owner's copies: a token another session
# rotated is picked up before this session's CLI spends the old one.
_LOGIN_SYNC_SECONDS = 2.0


async def sync_logins_periodically(sync: Callable[[], None]) -> None:
    """Run *sync* every couple of seconds until cancelled.

    Started with the CLI process and cancelled when it closes, so the first turn and
    the idle time between turns are covered too. Each run is a few file reads
    (0.2-2 ms), so it is done inline on the event loop.
    """
    # Imported here: every sandboxed launch imports this module, and asyncio adds ~25 ms.
    import asyncio  # noqa: FlagLocalImports

    while True:
        await asyncio.sleep(_LOGIN_SYNC_SECONDS)
        try:
            sync()
        except Exception:  # noqa: BLE001, RUF100 — logged; the next tick retries the sync
            logger.warning("In-turn login sync failed", exc_info=True)


def refresh_private_files(
    private_home: Path,
    owner_home: Path,
    seeded: dict[str, bytes],
    merge_keys: Mapping[str, str | None] = {},
    codecs: Mapping[str, QwenEncryptedTokens] = {},
    adopt: Sequence[str] = (),
) -> None:
    """Bring logins the owner refreshed since the seed into a running private home.

    The mirror of :func:`write_back_rotated_files`, so a session started before another
    session (or the host CLI) rotated a token picks up the new one instead of retrying a
    spent refresh token. A private file the CLI deleted (a failed refresh deletes its
    credentials) is restored from a newer owner copy. A linked file on either side is
    left alone, and *seeded* is updated to what was copied. The jail can
    change the private home at any time, so it is written only inside it and never
    through a link (see :func:`_private_entry`), and a refused write skips the file.

    *adopt* names files that may appear in the owner's home after the seed (the host
    CLI logs in). Such a file is copied in when the private home has no copy of it, and
    then tracked like the seeded ones.
    """
    names = [*seeded, *(name for name in adopt if name not in seeded)]
    for name in names:
        base = seeded.get(name)
        owner_file = owner_home / name
        private_file = private_home / name
        try:
            if owner_file.is_symlink() or private_file.is_symlink():
                if base is not None:  # an adopted name that is a link is skipped quietly each tick
                    logger.info("Not refreshing %s: a copy is a symbolic link", name)
                continue
            owner = _read_regular_bytes(owner_file)
            if owner is None or owner == base:
                continue
            private = _read_regular_bytes(private_file)
            if base is None:
                if private is None and _create_private_file(private_home, name, owner):
                    logger.info("Copied %s into %s from the owner's copy", name, private_home)
                    seeded[name] = owner
                continue
            if private is not None and _is_revoked_login(private) and not _is_revoked_login(owner):
                # A failed refresh emptied the login; take the owner's as if it were deleted.
                _unlink_private_file(private_home, name)
                private = None
            if private is None:
                if not _create_private_file(private_home, name, owner):
                    continue
                logger.info("Restored %s in %s from the owner's copy", name, private_home)
                seeded[name] = owner
                continue
            data = _three_way(name, base, owner, private, merge_keys, codecs, restore_missing=True)
            if data is None:
                continue
            if data != private:
                _replace_private_file(private_home, name, data, expected=private)
                logger.info("Refreshed %s in %s from the owner's copy", name, private_home)
            seeded[name] = owner
        except OSError as exc:
            logger.warning("Could not refresh %s in %s: %s", name, private_home, exc)


def set_sandbox_env(env: MutableMapping[str, str], tmpdir: Path) -> None:
    """Give sandboxed tools private scratch/runtime storage and no host desktop bus."""
    for key in DESKTOP_SESSION_ENV_VARS:
        env.pop(key, None)
    set_temp_env(env, tmpdir)
    env["XDG_RUNTIME_DIR"] = str(tmpdir)


def set_temp_env(env: MutableMapping[str, str], tmpdir: Path) -> None:
    tmp_value = str(tmpdir)
    for key in ("TMPDIR", "TMP", "TEMP", "TEMPDIR"):
        env[key] = tmp_value


def cleanup_private_tmpdir(tmpdir: Path | None) -> None:
    if tmpdir is None:
        return
    shutil.rmtree(tmpdir, ignore_errors=True)


_MAX_LAUNCHER_TARGET_ENV_BYTES = 1024 * 1024


def _launcher_target_environment(path: str) -> dict[str, str]:
    """Read bounded environment operations for the final target only."""
    with open(path, "rb") as stream:
        payload = stream.read(_MAX_LAUNCHER_TARGET_ENV_BYTES + 1)
    if len(payload) > _MAX_LAUNCHER_TARGET_ENV_BYTES:
        raise ValueError("Target environment payload is too large")
    data = json.loads(payload)
    if not isinstance(data, dict) or set(data) != {"inherit", "unset", "variables", "overrides"}:
        raise ValueError("Invalid target environment payload")
    inherit, unset = data["inherit"], data["unset"]
    variables, overrides = data["variables"], data["overrides"]
    if not isinstance(inherit, bool) or not isinstance(unset, list):
        raise ValueError("Invalid target environment operations")
    if any(not isinstance(name, str) for name in unset) or any(
        not isinstance(values, dict)
        or any(
            not isinstance(name, str) or not isinstance(value, str)
            for name, value in values.items()
        )
        for values in (variables, overrides)
    ):
        raise ValueError("Invalid target environment values")
    environment: dict[str, str] = strip_runner_auth_secrets(os.environ) if inherit else {}
    for name in unset:
        environment.pop(name, None)
    environment.update(variables)
    environment.update(overrides)
    return environment


def run_launcher(
    encoded_sandbox: str,
    target_path: str,
    argv: list[str],
    *,
    cwd: str | None = None,
    target_environment_path: str | None = None,
    env_overrides: Mapping[str, str] | None = None,
    _spawn_wrapped: bool = False,
) -> int:
    """
    Activate the sandbox and exec the wrapped target inside it.

    Runs in the launcher process (spawned by the parent spawn site, or
    re-exec'd under ``bwrap`` / ``sandbox-exec`` for spawn-time-wrap
    backends). Decodes the policy, optionally re-execs self under the
    backend wrap, activates the sandbox, then runs *target_path* with
    *argv* and returns its exit code.

    First strips the runner-auth secret from ``os.environ`` so it reaches
    neither the bwrap re-exec nor the final ``subprocess.run`` (both
    inherit ``os.environ``): the runner tunnel binding token must never
    reach the agent's target.

    :param encoded_sandbox: JSON-encoded :class:`SandboxPolicy`, as
        produced by ``_encode_json_arg(sandbox.to_jsonable())``.
    :param target_path: Absolute path to the wrapped executable to run
        inside the sandbox, e.g. ``"/usr/bin/python3"``.
    :param argv: Arguments passed to *target_path* (the launcher's own
        ``sys.argv[1:]``).
    :param env_overrides: Complete sanitized launch environment applied after
        pruning. Model credential values must be placeholders.
    :returns: The target process's exit code.
    :raises ValueError: If *encoded_sandbox* does not decode to a dict.
    """
    from omnigent.sandbox.copy_on_write import SHARED_ENVIRONMENT_VAR

    # Only the trusted re-exec program may adopt a previously installed wrap.
    if not _spawn_wrapped:
        os.environ.pop(_LAUNCHER_WRAPPED_ENV, None)
        os.environ.pop(_LAUNCHER_PRIVATE_TMPDIR_ENV, None)
    os.environ.pop(SHARED_ENVIRONMENT_VAR, None)
    for secret_name in RUNNER_AUTH_SECRET_ENV_VARS:
        os.environ.pop(secret_name, None)

    decoded = _decode_json_arg(encoded_sandbox)
    if not isinstance(decoded, dict):
        raise ValueError("Invalid launcher sandbox payload")
    # Restore broker exemptions for older launcher payloads before dotfile scans.
    sandbox = _restore_broker_socket_roots(SandboxPolicy.from_jsonable(decoded))

    # Older launcher payloads may not have frozen host-local choices. Resolve
    # them only on the host-side pass; the re-encoded policy carries the result.
    if sandbox.active and sandbox.backend_type in _SPAWN_WRAP_BACKENDS and not _spawn_wrapped:
        sandbox = get_backend(sandbox.backend_type).prepare_launcher_policy(sandbox)

    # Before any wrap / exec so neither the re-exec'd launcher nor the target
    # can see env vars the spawner didn't deliberately pass.
    _prune_environ_to_spawn_allowlist(sandbox)
    if sandbox.active and sandbox.backend_type in _SPAWN_WRAP_BACKENDS:
        for name in _STARTUP_HOOK_ENV_VARS:
            os.environ.pop(name, None)
    if env_overrides is not None:
        if sandbox.active and sandbox.backend_type in _SPAWN_WRAP_BACKENDS:
            _reject_startup_hook_overrides(env_overrides)
        os.environ.update(env_overrides)
        if sandbox.spawn_env_allowlist is not None:
            # Re-exec inherits sanitized values; only their names enter the policy.
            sandbox = with_spawn_env_allowlist(
                sandbox, [*sandbox.spawn_env_allowlist, *env_overrides]
            )

    # Unsandboxed children may launch their own runner and still need the hint.
    if sandbox.active:
        os.environ.pop(HOST_SANDBOX_BACKEND_ENV, None)

    # Re-exec under the backend wrap before activating the sandbox or target.
    # Only the trusted inner pass may skip this step.
    if sandbox.active and sandbox.backend_type in _SPAWN_WRAP_BACKENDS and not _spawn_wrapped:
        backend = get_backend(sandbox.backend_type)
        # Mint the private scratch tmpdir HERE, on the host, before the
        # wrap is built — the reference pattern from
        # ``_HelperProcessClient._start_locked``. The wrap bakes the
        # sandbox profile (seatbelt SBPL / bwrap binds) from ``sandbox``
        # right now, so the scratch dir has to be a write root *before*
        # that snapshot or the profile never grants it. Deferring the
        # ``create_private_tmpdir`` to the in-wrap pass (as before) left
        # the in-jail ``mkdtemp`` targeting ``$TMPDIR`` = the system
        # tempdir root, which the profile only granted a subpath of —
        # ``FileNotFoundError: No usable temporary directory`` on
        # seatbelt (bwrap masked it via its ``--tmpfs /tmp`` fallback).
        host_tmpdir = create_private_tmpdir()
        try:
            # Editable installs need the framework package inside the mount
            # namespace so the re-executed launcher can import itself.
            sandbox = with_additional_read_roots(sandbox, [Path(__file__).resolve().parents[1]])
            sandbox = with_additional_write_roots(sandbox, [host_tmpdir])
            set_sandbox_env(os.environ, host_tmpdir)
            # Name the dir for the in-wrap pass: it adopts this exact
            # path (no second mint) and owns the cleanup on exit.
            os.environ[_LAUNCHER_PRIVATE_TMPDIR_ENV] = str(host_tmpdir)
            # Re-invoke run_launcher via an INLINE python -c script
            # rather than re-running the launcher tempfile. Reason:
            # bwrap mounts ``/tmp`` as a fresh tmpfs, so the host's
            # ``/tmp/omnigent-sandbox-*`` script written by
            # ``create_exec_launcher`` is invisible inside the wrap.
            # ``python -c '<inline>'`` doesn't need a script file in
            # the sandbox view — the inline string travels through
            # argv. Bwrap's ``_ensure_executable_visible`` already
            # ensures ``sys.executable`` is reachable. The project
            # root is added to sys.path inside the inline so
            # ``omnigent.inner.sandbox`` imports succeed even when
            # the cwd is outside the project tree (terminal case).
            # The inline carries the RE-ENCODED policy so the in-wrap
            # pass decodes the same granted scratch root the profile
            # was built from.
            inline = _launcher_inline_source(
                target_path,
                sandbox,
                cwd=cwd,
                target_environment_path=target_environment_path,
                _spawn_wrapped=True,
            )
            launcher_argv = [sys.executable, "-I", "-c", inline, *argv]
            verify_sandbox_workspace(sandbox, cwd)
            wrapped = list(
                backend.wrap_launcher_argv(
                    launcher_argv,
                    sandbox,
                    Path(cwd or os.getcwd()),
                    target=target_path,
                )
            )
            if wrapped == launcher_argv:
                raise OSError(
                    f"Sandbox backend {sandbox.backend_type!r} did not wrap the launcher"
                )
            logger.info(
                "[omnigent-sandbox] spawn-time wrap re-exec backend=%s wrap_head=%s",
                sandbox.backend_type,
                wrapped[:3],
            )
            # ``os.execvp`` replaces the process; nothing after this
            # line runs unless the exec fails (which raises). On success
            # the in-wrap pass adopts ``tmpdir`` and cleans it up; this
            # ``except`` only fires if the wrap/exec never handed off.
            os.execvp(wrapped[0], wrapped)
        except BaseException:
            cleanup_private_tmpdir(host_tmpdir)
            raise

    tmpdir: Path | None = None
    if sandbox.active:
        inherited = os.environ.get(_LAUNCHER_PRIVATE_TMPDIR_ENV)
        if inherited:
            # In-wrap pass of a spawn-time-wrap backend: adopt the dir
            # the host pass minted and granted. Re-assert ``$TMPDIR`` in
            # case the env prune stripped it; do NOT mint a second dir
            # (that one wouldn't be in the baked profile).
            tmpdir = Path(inherited)
            set_sandbox_env(os.environ, tmpdir)
        else:
            # Single-pass active backends (no spawn-time re-exec, e.g.
            # ``windows_jobobject``): mint + grant + surface here.
            tmpdir = create_private_tmpdir()
            sandbox = with_additional_write_roots(sandbox, [tmpdir])
            set_sandbox_env(os.environ, tmpdir)
    # Checkpoints around activate + spawn so a hang in either step is
    # visible in the wrapper's stderr (the wrapper template enables INFO).
    logger.info(
        "[omnigent-sandbox] activating backend=%s active=%s target=%s",
        sandbox.backend_type,
        sandbox.active,
        target_path,
    )
    target_argv: list[str] = [target_path, *argv]
    if os.environ.get(_SANDBOX_STRACE_ENV):
        strace_bin = shutil.which("strace")
        if strace_bin is None:
            logger.warning(
                "%s set but strace is not on PATH; running target unwrapped.",
                _SANDBOX_STRACE_ENV,
            )
        else:
            # ``-f`` follows forks, ``-y`` annotates FDs with paths,
            # ``trace=file`` keeps the trace focused on the syscalls
            # where sandbox denials surface (openat/stat/mkdir/etc).
            target_argv = [
                strace_bin,
                "-f",
                "-y",
                "-e",
                "trace=file",
                "--",
                *target_argv,
            ]
            logger.warning(
                "[omnigent-sandbox] strace active; wrapping target with %s",
                strace_bin,
            )
    try:
        activate_sandbox(sandbox)
        logger.info("[omnigent-sandbox] activated; spawning target=%s", target_path)
        if target_environment_path is None:
            completed = subprocess.run(target_argv, cwd=cwd)
        else:
            target_environment = _launcher_target_environment(target_environment_path)
            target_environment.pop(SHARED_ENVIRONMENT_VAR, None)
            for secret_name in RUNNER_AUTH_SECRET_ENV_VARS:
                target_environment.pop(secret_name, None)
            if sandbox.active:
                target_environment.pop(HOST_SANDBOX_BACKEND_ENV, None)
            completed = subprocess.run(target_argv, cwd=cwd, env=target_environment)
        logger.info("[omnigent-sandbox] target exited rc=%s", completed.returncode)
        return int(completed.returncode)
    finally:
        cleanup_private_tmpdir(tmpdir)


def _read_launcher_env_overrides(path: str) -> dict[str, str]:
    """Load the snapshot from the private launcher, never from process arguments."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    with os.fdopen(os.open(path, flags), encoding="utf-8") as source:
        info = os.fstat(source.fileno())
        if not stat.S_ISREG(info.st_mode) or (
            os.name != "nt" and (info.st_uid != os.getuid() or info.st_mode & 0o077)
        ):
            raise OSError("Sandbox launcher environment snapshot must be an owner-only file")
        payloads = [
            line[len(_LAUNCHER_ENV_MARKER) :].strip()
            for line in source
            if line.startswith(_LAUNCHER_ENV_MARKER)
        ]
    if len(payloads) != 1:
        raise ValueError("Invalid sandbox launcher environment snapshot")
    decoded = _decode_json_arg(payloads[0])
    if not isinstance(decoded, dict) or any(
        not isinstance(value, str) for value in decoded.values()
    ):
        raise ValueError("Invalid sandbox launcher environment snapshot")
    return cast(dict[str, str], decoded)


def _launcher_inline_source(
    target_path: str,
    sandbox: SandboxPolicy,
    *,
    cwd: str | None = None,
    target_environment_path: str | None = None,
    env_overrides_path: str | None = None,
    _spawn_wrapped: bool = False,
) -> str:
    """Build the ``python -c`` program the exec launcher runs.

    basicConfig so ``run_launcher``'s INFO records reach stderr; the
    project root goes on ``sys.path`` so the import works from any cwd.
    """
    encoded = _encode_json_arg(sandbox.to_jsonable())
    overrides = (
        f"_read_launcher_env_overrides({env_overrides_path!r})"
        if env_overrides_path is not None
        else "None"
    )
    target_environment_argument = (
        f"target_environment_path={target_environment_path!r}, "
        if target_environment_path is not None
        else ""
    )
    return (
        "import logging, sys; "
        f"sys.path.insert(0, {str(_project_root())!r}); "
        "logging.basicConfig(level=logging.INFO, format='%(message)s', stream=sys.stderr); "
        "from omnigent.inner.sandbox import run_launcher, _read_launcher_env_overrides; "
        f"raise SystemExit(run_launcher({encoded!r}, {target_path!r}, sys.argv[1:], "
        f"cwd={cwd!r}, env_overrides={overrides}, "
        f"{target_environment_argument}"
        f"_spawn_wrapped={_spawn_wrapped!r}))"
    )


def _launcher_path_variants(path: Path) -> set[Path]:
    """Keep lexical names and every symlink hop that can redirect startup."""
    current = path.absolute()
    variants = {current, current.resolve()}
    for _ in range(40):
        for entry in [*reversed(current.parents), current]:
            if entry.is_symlink():
                target = entry.readlink()
                if not target.is_absolute():
                    target = entry.parent / target
                current = target / current.relative_to(entry)
                variants.add(current)
                break
        else:
            return variants
    raise OSError(f"Cannot validate sandbox launcher symlink chain: {path}")


def _isolated_launcher_import_roots(
    interpreter: str, *, sandbox: SandboxPolicy | None = None
) -> tuple[Path, ...]:
    """Read isolated startup paths without executing site or its .pth hooks."""
    program = """
import json, site, sys
print(json.dumps({
    'paths': sys.path,
    'base_sites': site.getsitepackages([sys.base_prefix]),
    'venv_sites': site.getsitepackages([sys.argv[1]]),
}))
"""
    try:
        venv = Path(interpreter).absolute().parent.parent
        completed = subprocess.run(
            [interpreter, "-I", "-S", "-c", program, str(venv)],
            cwd=os.path.abspath(os.sep),
            env={"PATH": os.defpath},
            capture_output=True,
            text=True,
            check=True,
            timeout=10,
        )
        metadata = json.loads(completed.stdout)
        paths = metadata["paths"]
        if (
            not isinstance(paths, list)
            or not paths
            or any(not isinstance(path, str) or not Path(path).is_absolute() for path in paths)
        ):
            raise ValueError("invalid isolated startup import roots")
        config = next(
            (
                candidate
                for candidate in (
                    Path(interpreter).absolute().parent / "pyvenv.cfg",
                    venv / "pyvenv.cfg",
                )
                if candidate.is_file()
            ),
            None,
        )
        in_venv = config is not None
        include_system = True
        if config is not None:
            for line in config.read_text(encoding="utf-8").splitlines():
                key, _, value = line.partition("=")
                if key.strip().lower() == "include-system-site-packages":
                    include_system = value.strip().lower() == "true"
        site_paths = metadata["venv_sites"] if in_venv else []
        if include_system:
            site_paths += metadata["base_sites"]
        roots = {Path(path) for path in [*paths, *site_paths]}
        for site_path in site_paths:
            site_dir = Path(site_path)
            if not site_dir.is_dir():
                continue
            for pth in sorted(site_dir.glob("*.pth")):
                if sandbox is not None:
                    _validate_trusted_hardlink_aliases(
                        sandbox, _launcher_path_variants(pth), set()
                    )
                for line in pth.read_text(encoding="utf-8").splitlines():
                    if not line or line.startswith("#"):
                        continue
                    if line.startswith(("import ", "import\t")):
                        roots.update(_trusted_pth_import_roots(pth, line))
                        continue
                    roots.add(site_dir / line.strip())
        return tuple(sorted(roots))
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as exc:
        if isinstance(exc, OSError) and (
            "unsupported .pth" in str(exc) or "mutable hard-link alias" in str(exc)
        ):
            raise
        raise OSError("Cannot validate sandbox launcher isolated startup imports") from None


def _trusted_pth_import_roots(pth: Path, line: str) -> set[Path]:
    """Accept only startup hooks whose import roots can be inspected as data."""
    if pth.name == "distutils-precedence.pth" and line == (
        "import os; var = 'SETUPTOOLS_USE_DISTUTILS'; enabled = os.environ.get(var, 'local') "
        "== 'local'; enabled and __import__('_distutils_hack').add_shim(); "
    ):
        return set()
    if pth.name == "a1_coverage.pth" and line == (
        'import sys; exec(\'import os\\n\\nif os.getenv("COVERAGE_PROCESS_START") or '
        'os.getenv("COVERAGE_PROCESS_CONFIG"):\\n try:\\n  import coverage\\n '
        'except:\\n  pass\\n else:\\n  coverage.process_startup(slug="pth")\')'
    ):
        return set()
    match = _EDITABLE_PTH_IMPORT.fullmatch(line)
    if match is None:
        raise OSError(f"Cannot validate sandbox launcher: unsupported .pth startup form in {pth}")
    finder = pth.parent / f"{match.group(1)}.py"
    try:
        source = ast.parse(finder.read_text(encoding="utf-8"))
        mapping: object = None
        namespaces: object = None
        finder_name: str | None = None
        for statement in source.body:
            if isinstance(statement, (ast.Assign, ast.AnnAssign)):
                targets = (
                    statement.targets if isinstance(statement, ast.Assign) else [statement.target]
                )
                for target in targets:
                    if isinstance(target, ast.Name) and target.id in ("MAPPING", "NAMESPACES"):
                        if statement.value is None:
                            raise ValueError("missing editable finder assignment")
                        value = ast.literal_eval(statement.value)
                        if target.id == "MAPPING":
                            mapping = value
                        else:
                            namespaces = value
                    if isinstance(target, ast.Name) and target.id == "PATH_PLACEHOLDER":
                        value = statement.value
                        if isinstance(value, ast.BinOp) and isinstance(value.op, ast.Add):
                            finder_name = ast.literal_eval(value.left)
        if not isinstance(mapping, dict) or not isinstance(namespaces, dict):
            raise ValueError("missing editable finder roots")
        if not isinstance(finder_name, str):
            raise ValueError("missing editable finder name")
        templates = (
            _SETUPTOOLS_EDITABLE_FINDER_TEMPLATE,
            _SETUPTOOLS_EDITABLE_FINDER_TEMPLATE_70,
            _SETUPTOOLS_EDITABLE_FINDER_TEMPLATE_68_2,
            _SETUPTOOLS_EDITABLE_FINDER_TEMPLATE_68_1_2,
            _SETUPTOOLS_EDITABLE_FINDER_TEMPLATE_68_1_0,
            _SETUPTOOLS_EDITABLE_FINDER_TEMPLATE_68_0,
        )
        actual = ast.dump(source, include_attributes=False)
        if not any(
            actual
            == ast.dump(
                ast.parse(
                    template.format(name=finder_name, mapping=mapping, namespaces=namespaces)
                ),
                include_attributes=False,
            )
            for template in templates
        ):
            raise ValueError("editable finder implementation differs from its installed template")
        values = [*mapping.values(), *(path for group in namespaces.values() for path in group)]
        if any(not isinstance(path, str) or not Path(path).is_absolute() for path in values):
            raise ValueError("invalid editable finder root")
        return {Path(path) for path in values}
    except (OSError, SyntaxError, ValueError, TypeError, StopIteration, KeyError) as exc:
        raise OSError(
            f"Cannot validate sandbox launcher: unsupported .pth editable finder {finder}"
        ) from exc


def _reject_startup_hook_overrides(overrides: Mapping[str, str]) -> None:
    if any(overrides.get(name) for name in _STARTUP_HOOK_ENV_VARS):
        raise OSError(
            "Cannot build sandbox exec launcher: coverage startup environment is unsupported"
        )


def _validate_launcher_write_grants(
    sandbox: SandboxPolicy, entries: set[Path], trees: set[Path]
) -> None:
    for grant in [*sandbox.write_roots, *sandbox.write_files]:
        for writable in _launcher_path_variants(grant):
            for trusted in entries | trees:
                if trusted.is_relative_to(writable) or (
                    trusted in trees and writable.is_relative_to(trusted)
                ):
                    raise OSError(
                        f"Cannot build sandbox exec launcher: write grant {str(grant)!r} "
                        f"conflicts with trusted launcher runtime {str(trusted)!r}. "
                        "The interpreter, runtime libraries, and framework imports must "
                        "be outside sandbox write grants; run Omnigent from a separate "
                        "read-only installation (including its venv)."
                    )


def _validate_trusted_hardlink_aliases(
    sandbox: SandboxPolicy, entries: set[Path], trees: set[Path]
) -> None:
    """Reject trusted inodes that a worker could change through any hard link."""
    visited_directories: set[tuple[int, int]] = set()
    pending = [(path, False) for path in entries] + [(path, True) for path in trees]
    entries_seen = 0
    while pending:
        entries_seen += 1
        if entries_seen > _MAX_TRUSTED_RUNTIME_ENTRIES:
            raise OSError("Cannot validate trusted runtime: too many entries")
        path, recursive = pending.pop()
        try:
            link_info = path.lstat()
        except FileNotFoundError:
            continue
        except OSError as exc:
            raise OSError(f"Cannot validate trusted runtime inode: {path}") from exc
        if stat.S_ISLNK(link_info.st_mode):
            variants = _launcher_path_variants(path)
            try:
                target_info = path.stat()
            except FileNotFoundError:
                target_info = None
            _validate_launcher_write_grants(
                sandbox,
                set() if target_info is None or stat.S_ISDIR(target_info.st_mode) else variants,
                variants if target_info is None or stat.S_ISDIR(target_info.st_mode) else set(),
            )
        try:
            info = path.stat()
        except FileNotFoundError:
            continue
        except OSError as exc:
            raise OSError(f"Cannot validate trusted runtime inode: {path}") from exc
        if stat.S_ISDIR(info.st_mode):
            identity = (info.st_dev, info.st_ino)
            if not recursive or identity in visited_directories:
                continue
            visited_directories.add(identity)
            try:
                with os.scandir(path) as children:
                    for child in children:
                        pending.append((Path(child.path), True))
                        if len(pending) + entries_seen > _MAX_TRUSTED_RUNTIME_ENTRIES:
                            raise OSError("Cannot validate trusted runtime: too many entries")
            except OSError as exc:
                raise OSError(f"Cannot validate trusted runtime inode: {path}") from exc
        elif stat.S_ISREG(info.st_mode) and info.st_nlink > 1:
            if (
                sys.platform == "darwin"
                or info.st_uid == os.geteuid()
                or info.st_mode & (stat.S_IWGRP | stat.S_IWOTH)
                or os.access(path, os.W_OK)
            ):
                raise OSError(
                    "Cannot validate trusted runtime: mutable hard-link alias "
                    f"for {path}; install trusted runtime files as copies"
                )
            if sys.platform == "linux":
                try:
                    acl = os.getxattr(path, "system.posix_acl_access")
                except OSError as exc:
                    if exc.errno != errno.ENODATA:
                        raise OSError(f"Cannot validate trusted runtime ACL: {path}") from exc
                else:
                    if acl:
                        raise OSError(
                            "Cannot validate trusted runtime: mutable hard-link alias "
                            f"for {path}; install trusted runtime files as copies"
                        )


def _project_import_inode_roots(root: Path) -> tuple[set[Path], set[Path]]:
    """Find files under an editable root that Python can import before containment."""
    entries: set[Path] = set()
    trees = {root / "omnigent", root / "__pycache__"}
    try:
        children = list(root.iterdir())
    except FileNotFoundError:
        return entries, trees
    except OSError as exc:
        raise OSError(f"Cannot validate sandbox launcher import root: {root}") from exc
    for child in children:
        if child.name in {"omnigent", "__pycache__"}:
            continue
        if any(
            child.name.endswith(suffix) and child.name[: -len(suffix)].isidentifier()
            for suffix in _IMPORT_SUFFIXES
        ):
            entries.add(child)
        elif (
            child.name.isidentifier()
            and child.is_dir()
            and any((child / f"__init__{suffix}").exists() for suffix in _IMPORT_SUFFIXES)
        ):
            trees.add(child)
    return entries, trees


def _shared_python_runtime_entries(stdlib_roots: set[Path]) -> set[Path]:
    """Name shared Python binaries beside stdlib roots without scanning whole prefixes."""
    entries: set[Path] = set()
    for stdlib in stdlib_roots:
        if re.fullmatch(r"python\d+\.\d+[a-z]*", stdlib.name) is None:
            continue
        prefix = stdlib.parent.parent
        libraries = {stdlib.parent, prefix / "lib", prefix / "lib64"}
        for library in libraries:
            for directory in (library, *library.glob("*-linux-gnu")):
                for pattern in (f"lib{stdlib.name}*.so*", f"lib{stdlib.name}*.dylib"):
                    entries.update(directory.glob(pattern))
        if prefix.parent.name == "Versions" and prefix.parent.parent.name.endswith(".framework"):
            binary = prefix / prefix.parent.parent.name.removesuffix(".framework")
            if binary.is_file() or binary.is_symlink():
                entries.add(binary)
    return entries


def _interpreter_startup_entries(executable: Path) -> set[Path]:
    """Name the config files this executable reads beside itself before containment."""
    return {
        executable.parent / "pyvenv.cfg",
        executable.parent.parent / "pyvenv.cfg",
        executable.with_name(executable.name + "._pth"),
    }


def _validate_launcher_runtime(sandbox: SandboxPolicy) -> None:
    """Reject writes to code or startup configuration used before containment."""
    if not sandbox.active or sandbox.backend_type not in _SPAWN_WRAP_BACKENDS:
        return

    # Prefixes are replacement-sensitive entries, not writable subtrees:
    # /usr/local/workspace is safe when the interpreter prefix is /usr/local.
    entries = {
        Path(sys.prefix),
        Path(sys.base_prefix),
        Path(sys.exec_prefix),
        Path(sys.base_exec_prefix),
    }
    project_root = _project_root()
    project_roots = _launcher_path_variants(project_root) | _launcher_path_variants(
        Path(__file__).absolute().parents[2]
    )
    entries.add(project_root)
    trees = set(project_roots)
    # Broad paths reject ancestor write grants; scan only code Python may load.
    startup_trees: set[Path] = set()
    for prefix in list(entries):
        entries.add(prefix / "pyvenv.cfg")
        trees.update(prefix / name for name in ("lib", "lib64", "Lib", "DLLs"))
    for executable in _launcher_path_variants(Path(sys.executable)):
        entries.add(executable)
        entries.update(_interpreter_startup_entries(executable))
        trees.add(executable.parent.parent / "lib")

    paths = sysconfig.get_paths()
    startup_trees.update(
        Path(paths[key]) for key in ("stdlib", "platstdlib", "purelib", "platlib")
    )
    startup_trees.update(Path(path) for path in site.getsitepackages())
    python_library_name = Path(paths["stdlib"]).name
    runtime_stdlibs = {Path(paths[key]) for key in ("stdlib", "platstdlib")}
    for prefix in (
        Path(sys.prefix),
        Path(sys.base_prefix),
        Path(sys.exec_prefix),
        Path(sys.base_exec_prefix),
    ):
        runtime_stdlibs.update(
            prefix / library / python_library_name for library in ("lib", "lib64")
        )
    for executable in _launcher_path_variants(Path(sys.executable)):
        runtime_root = executable.parent.parent
        runtime_stdlibs.update(
            runtime_root / library / python_library_name for library in ("lib", "lib64")
        )
        startup_trees.update(
            runtime_root / library / python_library_name / "site-packages"
            for library in ("lib", "lib64")
        )
    entries.update(_shared_python_runtime_entries(runtime_stdlibs))
    # copy_on_write imports _proc (and psutil) before the spawn-time wrap.
    dependency = importlib.util.find_spec("psutil")
    if dependency is None or dependency.origin is None:
        raise OSError("Cannot validate sandbox launcher runtime: psutil has no import path")
    entries.add(Path(dependency.origin))
    startup_trees.update(Path(path) for path in dependency.submodule_search_locations or [])
    trees.update(startup_trees)

    trusted_entries = {variant for path in entries for variant in _launcher_path_variants(path)}
    trusted_trees = {variant for path in trees for variant in _launcher_path_variants(path)}
    # Reject mutable interpreter/site files before running the startup probe.
    _validate_launcher_write_grants(sandbox, trusted_entries, trusted_trees)
    import_entries, import_trees = _project_import_inode_roots(project_root)
    inode_entries = trusted_entries | {
        variant for path in import_entries for variant in _launcher_path_variants(path)
    }
    inode_trees = {
        variant for path in startup_trees for variant in _launcher_path_variants(path)
    } | {variant for path in import_trees for variant in _launcher_path_variants(path)}
    _validate_trusted_hardlink_aliases(sandbox, inode_entries, inode_trees)
    # The parent may add workspaces to sys.path. Only isolated startup roots,
    # including .pth additions, are imported by the launcher before containment.
    isolated_trees = {
        variant
        for path in _isolated_launcher_import_roots(sys.executable, sandbox=sandbox)
        for variant in _launcher_path_variants(path)
    }
    _validate_launcher_write_grants(sandbox, set(), isolated_trees)
    _validate_trusted_hardlink_aliases(sandbox, set(), isolated_trees - project_roots)


# Host-side opt-out for the workspace link check. It is read from the runner's
# own environment: the sandboxed agent gets its environment from the spawn allowlist, so it can
# neither set this nor change the runner's environment.
WORKSPACE_LINK_OPT_OUT_ENV = "OMNIGENT_ALLOW_WORKSPACE_LINKS"
# Linux's MAXSYMLINKS; a longer chain fails to resolve anyway.
_MAX_WORKSPACE_LINK_HOPS = 40


class WorkspaceLinkRefused(ValueError):
    """A sandboxed launch whose workspace crosses a link that was re-pointed or swapped in."""


@dataclass(frozen=True)
class RefusedWorkspaceLink:
    """The first link on a workspace path that a sandboxed launch refuses."""

    link: Path
    target: Path
    grant: Path | None
    reason: str


def _pins_workspace(policy: SandboxPolicy) -> bool:
    # Only spawn-time-wrap backends confine the filesystem; the Windows job object does not.
    return policy.active and policy.backend_type in _SPAWN_WRAP_BACKENDS


def pins_session_workspace(spec: OSEnvSpec) -> bool:
    """Whether a launch decided from *spec* alone pins its workspace name.

    :func:`pin_session_workspace` pins exactly when this is true, so a caller that must hand it
    the name the caller gave can check first which of the two names a launch will bind.
    """
    sandbox_spec = spec.sandbox or _default_sandbox_for_platform()
    return sandbox_spec.type in _SPAWN_WRAP_BACKENDS


def _without_extended_prefix(target: str, *, windows: bool) -> str:
    """Drop the ``\\\\?\\`` prefix that Windows ``os.readlink`` returns, as grants lack it."""
    if not windows:
        return target
    if target.startswith("\\\\?\\UNC\\"):
        return "\\\\" + target[8:]
    if target.startswith("\\\\?\\"):
        return target[4:]
    return target


def _is_under(path: Path, root: Path) -> bool:
    return path == root or root in path.parents


def capture_workspace_pin(workspace: Path) -> WorkspacePin:
    """Pin ``workspace`` by its resolved path and the directory identity behind it."""
    real = os.path.realpath(workspace)
    status = os.stat(real)
    return WorkspacePin(path=real, device=status.st_dev, inode=status.st_ino)


def verify_workspace_pin(
    pin: WorkspacePin,
    *,
    raw: Path | None = None,
    write_roots: Sequence[Path] = (),
) -> None:
    """Refuse a launch whose workspace now resolves to a path other than the pinned one.

    A link swapped in at or above the workspace changes what its path resolves to, so it is
    refused on every later call. A directory replaced in place (re-created, renamed into
    place, remounted) keeps its resolved path and is accepted: that is ordinary work, and the
    sandbox cannot use it to move the workspace. ``raw``, the path as the launch names it, is
    checked as well when given.
    """
    grant = next((root for root in write_roots if _is_under(Path(pin.path), root)), None)
    current = os.path.realpath(pin.path)
    if current != pin.path:
        raise WorkspaceLinkRefused(
            _swapped_workspace_message(pin, f"now resolves to {current}", grant)
        )
    if raw is not None:
        named = os.path.realpath(raw)
        if named != pin.path:
            detail = f"is now reached as {raw} and resolves to {named}"
            raise WorkspaceLinkRefused(_swapped_workspace_message(pin, detail, grant))
    try:
        os.stat(pin.path)
    except OSError as exc:
        raise WorkspaceLinkRefused(
            _swapped_workspace_message(pin, f"can no longer be read ({exc.strerror})", grant)
        ) from exc


def _swapped_workspace_message(pin: WorkspacePin, detail: str, grant: Path | None) -> str:
    where = f" under the write grant {grant}" if grant is not None else ""
    return (
        f"os_env workspace {pin.path} {detail}, but the session pinned it{where} when it "
        "started; the sandbox could have re-pointed that link. Refusing to launch: "
        "restore the workspace directory. The pin lasts as long as the process that "
        "launches the sandbox, so a new session does not clear it; restarting the runner does."
    )


def verify_sandbox_workspace(sandbox: SandboxPolicy, cwd: str | os.PathLike[str] | None) -> None:
    """Re-check the session's pinned workspace before a policy is wrapped or spawned.

    A process cwd that the sandbox binds must resolve inside the pinned workspace or under a
    root the policy already grants (a terminal's private directory, for example).
    """
    pin = sandbox.workspace_pin
    if pin is None:
        return
    verify_workspace_pin(pin, write_roots=sandbox.write_roots)
    if cwd is None:
        return
    real_cwd = Path(os.path.realpath(cwd))
    granted = [*sandbox.write_roots, *(sandbox.read_roots or [])]
    if not (
        _is_under(real_cwd, Path(pin.path))
        or any(_is_under(real_cwd, Path(os.path.realpath(root))) for root in granted)
    ):
        raise WorkspaceLinkRefused(
            f"os_env cwd {str(cwd)!r} resolves to {real_cwd}, outside the pinned workspace "
            f"{pin.path} and every granted root; refusing to launch. Start the "
            "session in its workspace."
        )


def find_refused_workspace_link(
    raw_cwd: Path,
    grants: Sequence[Path],
    *,
    refuse_links_under_grants: bool = False,
    allow_hidden: Sequence[str] = DEFAULT_CWD_ALLOW_HIDDEN,
) -> RefusedWorkspaceLink | None:
    """Return the first link on ``raw_cwd``'s path that a sandboxed session must not start on.

    Walks the path as written and then each link's target, so a link reached through a
    target is checked too (a user's link above a grant can be re-pointed by the agent). A
    link whose parent lies under a write grant is refused when its target leaves every
    grant, or when it lands on a dot-named path under the grant that the dotfile masker
    hides (a name ``allow_hidden`` lists, or any with ``"*"``, is not hidden). Links outside
    every grant are followed but not refused. With
    ``refuse_links_under_grants``, any link under a grant is refused, whatever its target,
    because the sandbox could have written it.
    """
    real_grants = [Path(os.path.realpath(grant)) for grant in grants]
    absolute = Path(os.path.abspath(raw_cwd))
    prefix = Path(absolute.anchor)
    pending = list(absolute.parts[1:])
    hops = 0
    while pending:
        part = pending.pop(0)
        if part in ("", "."):
            continue
        if part == "..":
            prefix = prefix.parent
            continue
        candidate = prefix / part
        if not candidate.is_symlink():
            prefix = candidate
            continue
        hops += 1
        try:
            raw_target = _without_extended_prefix(os.readlink(candidate), windows=os.name == "nt")
        except OSError:
            return RefusedWorkspaceLink(candidate, candidate, None, "cannot be read")
        if hops > _MAX_WORKSPACE_LINK_HOPS:
            return RefusedWorkspaceLink(
                candidate, candidate, None, "is part of a link chain too long to resolve"
            )
        target = Path(raw_target) if Path(raw_target).is_absolute() else prefix / raw_target
        holding = [grant for grant in real_grants if _is_under(prefix, grant)]
        if holding and refuse_links_under_grants:
            return RefusedWorkspaceLink(candidate, target, holding[0], "sits under a write grant")
        if holding:
            resolved = Path(
                os.path.normpath(os.path.join(os.path.realpath(target.parent), target.name))
            )
            staying = [grant for grant in real_grants if _is_under(resolved, grant)]
            if not staying:
                return RefusedWorkspaceLink(
                    candidate,
                    target,
                    holding[0],
                    "its target leaves the write grant",
                )
            grant = max(staying, key=lambda item: len(item.parts))
            relative = resolved.relative_to(grant)
            top = relative.parts[0] if relative.parts else ""
            if top.startswith(".") and "*" not in allow_hidden and top not in allow_hidden:
                return RefusedWorkspaceLink(
                    candidate,
                    target,
                    grant,
                    f"its target lands on {relative.parts[0]}, a dot-named path the dotfile "
                    "masker hides",
                )
        # Restart from the root of the target, so the rest of the path resolves through it.
        prefix = Path(target.anchor)
        pending = [*target.parts[1:], *pending]
    return None


def _declared_write_grants(spec: OSEnvSpec, raw_cwd: Path) -> list[Path]:
    """Every write grant the spec declares, relative ones joined to the raw path."""
    grants: list[Path] = []
    if spec.sandbox is not None:
        for grant in [
            *(g.path for g in spec.sandbox.write_path_specs),
            *(spec.sandbox.write_files or []),
        ]:
            expanded = Path(os.path.expanduser(grant))
            joined = expanded if expanded.is_absolute() else raw_cwd / expanded
            grants.append(Path(os.path.normpath(joined)))
    return grants


def _session_write_grants(
    spec: OSEnvSpec, raw_cwd: Path, *, allow_hidden: Sequence[str] = DEFAULT_CWD_ALLOW_HIDDEN
) -> list[Path]:
    """The write grants that may vouch for a link target, joined to the raw path.

    Each grant is judged against the other grants, never against itself or another
    spelling of it: a grant that the sandbox could have re-pointed (a ``.`` grant whose
    workspace became a link) must not vouch for its own target. Grants that resolve inside
    the judged grant are left out too, since they follow the same link. Resolved policy
    roots are not used at all, because they follow such a swap.
    """
    grants = _declared_write_grants(spec, raw_cwd)
    real = [Path(os.path.realpath(grant)) for grant in grants]
    return [
        grant
        for grant, own in zip(grants, real, strict=True)
        if find_refused_workspace_link(
            grant,
            [
                other
                for other, theirs in zip(grants, real, strict=True)
                if not _is_under(theirs, own)
            ],
            allow_hidden=allow_hidden,
        )
        is None
    ]


# Session workspace pins, keyed by the workspace path as written. A pin records the resolved
# path a workspace had when a sandboxed launch first bound it. It lives for the launching
# process, not on any spec object, so a clone, a re-dispatch or a harness encoding cannot drop
# it. A harness in its own process (claude-sdk) starts empty when that process is replaced.
_WORKSPACE_PINS: dict[str, WorkspacePin] = {}
_WORKSPACE_PINS_LOCK = threading.Lock()


def _registered_workspace_pin(real_cwd: Path) -> WorkspacePin | None:
    """The innermost pinned workspace that ``real_cwd`` lies in, if any."""
    with _WORKSPACE_PINS_LOCK:
        pins = list(_WORKSPACE_PINS.values())
    holding = [pin for pin in pins if _is_under(real_cwd, Path(pin.path))]
    return max(holding, key=lambda pin: len(pin.path), default=None)


def with_registered_workspace_pin(
    policy: SandboxPolicy, cwd: str | os.PathLike[str]
) -> SandboxPolicy:
    """Attach the pin of the workspace ``cwd`` lies in, so each spawn verifies it."""
    if not _pins_workspace(policy):
        return policy
    pin = _registered_workspace_pin(Path(os.path.realpath(cwd)))
    if pin is None:
        return policy
    return replace(policy, workspace_pin=pin)


def _collapse_dotdot_before_links(path: Path) -> Path:
    """Drop each ``..`` whose preceding path holds no link, as the kernel resolves it.

    A ``..`` after a link stays: the kernel climbs out of the link's target, which the name
    does not show, so the caller refuses it. ``path`` must be absolute.
    """
    parts: list[str] = []
    for part in path.parts:
        if part != "..":
            parts.append(part)
        elif len(parts) <= 1:
            continue
        elif any(os.path.islink(Path(*parts[: index + 1])) for index in range(len(parts))):
            parts.append(part)
        else:
            parts.pop()
    return Path(*parts)


def _may_repin(spec: OSEnvSpec, workspace: Path) -> bool:
    """Whether a pinned name that now resolves elsewhere may be pinned to its new target.

    A link on the name's path under a declared write grant could have been re-pointed by the
    sandbox, so it stays refused; the runner's opt-out covers only the grant check.
    A link that no grant covers is one the user re-points, and it is followed as before.
    """
    if not workspace.is_dir():
        return False
    return (
        find_refused_workspace_link(
            workspace, _declared_write_grants(spec, workspace), refuse_links_under_grants=True
        )
        is None
    )


def pin_session_workspace(
    spec: OSEnvSpec, raw_cwd: Path, *, policy: SandboxPolicy | None = None
) -> Path:
    """Return the directory a launch at ``raw_cwd`` binds, pinning it on first sandboxed use.

    Each sandboxed launch checks the raw path against its spec's grants (refusing links that
    predate the session, unless the runner opts out). The first one registers the workspace's
    resolved path. Every later launch of that workspace also verifies the registration and
    returns the pinned path, so no launch path binds a name that a sandboxed agent may have
    swapped. When
    the name now resolves elsewhere, it is re-pinned only if ``_may_repin`` allows it.
    Sandboxes that are inactive, or whose backend does not wrap spawns, keep resolving the path.
    """
    # Inactive sandboxes resolve the path physically, as they always have.
    physical = Path(raw_cwd).resolve(strict=False)
    if policy is None:
        # Decided from the spec alone: a caller may have resolved its policy elsewhere, and the
        # launch resolves its own policy after this call anyway.
        pins = pins_session_workspace(spec)
    else:
        pins = _pins_workspace(policy)
    if not pins:
        return physical
    # Each workspace is pinned on its own, so an absolute os_env cwd above the session's
    # workspace, or a sibling checkout, is pinned and verified as the workspace it names.
    # ``..`` is collapsed first, so only one that follows a link reaches the check below.
    # Only a relative name reads the process cwd, which a re-cloned checkout may have deleted.
    named = Path(raw_cwd)
    absolute = _collapse_dotdot_before_links(
        named if named.is_absolute() else Path(os.getcwd()) / named
    )
    if ".." in absolute.parts:
        raise WorkspaceLinkRefused(
            f"os_env cwd {str(raw_cwd)!r} must not contain '..' after a symlink while its "
            "sandbox is active; give the workspace path without it"
        )
    key = str(absolute)
    with _WORKSPACE_PINS_LOCK:
        pin = _WORKSPACE_PINS.get(key)
    if pin is not None:
        try:
            verify_workspace_pin(pin, raw=absolute)
        except WorkspaceLinkRefused:
            if not _may_repin(spec, absolute):
                raise
        else:
            # The pin shows the target has not moved; this spec's own grants still decide.
            _refuse_pre_session_link(spec, absolute)
            return Path(pin.path)
    _refuse_pre_session_link(spec, absolute)
    if not absolute.is_dir():
        # Nothing to pin yet; the launch fails on the missing workspace as it always has.
        return physical
    captured = capture_workspace_pin(absolute)
    with _WORKSPACE_PINS_LOCK:
        if pin is None:
            captured = _WORKSPACE_PINS.setdefault(key, captured)
        else:
            _WORKSPACE_PINS[key] = captured
    return Path(captured.path)


def _refuse_pre_session_link(spec: OSEnvSpec, workspace: Path) -> None:
    """Refuse a link on ``workspace``'s path that the spec's grants do not allow."""
    if _workspace_link_opt_out():
        return
    allow_hidden = _allowed_hidden(spec)
    link = find_refused_workspace_link(
        workspace,
        _session_write_grants(spec, workspace, allow_hidden=allow_hidden),
        allow_hidden=allow_hidden,
    )
    if link is not None:
        raise WorkspaceLinkRefused(_pre_session_link_message(workspace, link))


def _allowed_hidden(spec: OSEnvSpec) -> Sequence[str]:
    """The top-level dot-names the spec's sandbox leaves unmasked."""
    sandbox = spec.sandbox or _default_sandbox_for_platform()
    if sandbox.cwd_allow_hidden is not None:
        return sandbox.cwd_allow_hidden
    return DEFAULT_CWD_ALLOW_HIDDEN


def _workspace_link_opt_out() -> bool:
    return os.environ.get(WORKSPACE_LINK_OPT_OUT_ENV, "").strip().lower() in (
        "1",
        "true",
        "yes",
    )


def _pre_session_link_message(workspace: Path, link: RefusedWorkspaceLink) -> str:
    grant = f" under the write grant {link.grant}" if link.grant is not None else ""
    return (
        f"os_env workspace path crosses {link.link}{grant}: the link {link.reason} "
        f"({link.target}). Refusing to launch because the sandbox could have re-pointed it. "
        f"Fix: move the link so it stays inside its grant, or point the workspace "
        f"at its real directory. To launch anyway, set {WORKSPACE_LINK_OPT_OUT_ENV}=1 "
        "in the runner's environment (operator opt-out; the guard is on by default). "
        f"Workspace: {workspace}."
    )


def create_exec_launcher(
    target_path: str,
    sandbox: SandboxPolicy,
    *,
    cwd: str | None = None,
    target_environment_path: str | None = None,
    env_overrides: Mapping[str, str] | None = None,
) -> str:
    """Write an executable launcher that runs ``target_path`` inside ``sandbox``.

    Callers hand the returned path to spawners that ``execve`` it
    directly (the Claude Agent SDK, tmux, the ACP/qwen/kimi/goose/pi
    executors), so the file must be executable by the kernel on its
    own.

    :param target_path: The real binary the launcher ultimately spawns.
    :param sandbox: Policy baked into the launcher and applied before the spawn.
    :param env_overrides: Complete sanitized launch environment snapshot, retained
        in the owner-only script until caller cleanup. Model credential values
        must be placeholders; ordinary paths, flags, and settings are preserved.
    :returns: Path to the launcher script; the caller owns deleting it.
    :raises OSError: If the interpreter cannot be named or write grants could
        poison the launcher's trusted runtime before containment.
    :raises ValueError: If a write grant includes the launcher directory.
    """
    if target_environment_path is not None and not Path(target_environment_path).is_absolute():
        raise ValueError("Target environment payload path must be absolute")
    if sandbox.tcp_egress and sandbox.tcp_egress_socket_path is None:
        raise ValueError("tcp_egress requires its parent broker before creating a launcher")
    verify_sandbox_workspace(sandbox, cwd)
    if sandbox.active and sandbox.backend_type in _SPAWN_WRAP_BACKENDS and env_overrides:
        _reject_startup_hook_overrides(env_overrides)
    launcher_dir = Path(tempfile.gettempdir()).resolve(strict=False)
    if sandbox.active:
        for root in [*sandbox.write_roots, *sandbox.write_files]:
            if launcher_dir.is_relative_to(root.resolve(strict=False)):
                raise ValueError(
                    f"Sandbox write grant {root} exposes the host launcher directory. "
                    "Grant a dedicated scratch directory instead of the host temporary root."
                )
        if sandbox.backend_type in _SPAWN_WRAP_BACKENDS:
            sandbox = with_additional_read_roots(sandbox, [_project_root() / "omnigent"])
            # Path-based spawners may filter the launcher environment. Freeze
            # host-local choices here, immediately before encoding the policy.
            sandbox = get_backend(sandbox.backend_type).prepare_launcher_policy(sandbox)
    interpreter = sys.executable
    if not interpreter:
        raise OSError(
            "Cannot build the sandbox exec launcher: sys.executable is empty, so "
            "the launcher has no interpreter to invoke. Run omnigent under a "
            "regular Python installation, or disable the CLI sandbox wrap."
        )

    _validate_launcher_runtime(sandbox)
    suffix = ".py" if os.name == "nt" else ".sh"
    fd, path = tempfile.mkstemp(prefix="omnigent-sandbox-", suffix=suffix, dir=launcher_dir)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            if sandbox.active:
                _validate_launcher_write_grants(
                    sandbox, _launcher_path_variants(Path(path)), set()
                )
            inline = (
                _launcher_inline_source(
                    target_path,
                    sandbox,
                    cwd=cwd,
                    env_overrides_path=path,
                    target_environment_path=target_environment_path,
                )
                if env_overrides is not None
                else _launcher_inline_source(
                    target_path, sandbox, cwd=cwd, target_environment_path=target_environment_path
                )
            )
            if os.name == "nt":
                # The py launcher selects this interpreter through the shebang.
                script = f"#!{interpreter} -I\n{inline}\n"
            else:
                # A native shell shebang also supports Python wrapper scripts
                # and interpreter paths containing spaces.
                startup_env = (
                    "unset COVERAGE_PROCESS_START COVERAGE_PROCESS_CONFIG\n"
                    if sandbox.active and sandbox.backend_type in _SPAWN_WRAP_BACKENDS
                    else ""
                )
                script = (
                    f"#!/bin/sh\n{startup_env}exec {shlex.quote(interpreter)} -I -c "
                    f'{shlex.quote(inline)} "$@"\n'
                )
            if env_overrides is not None:
                snapshot = _encode_json_arg(cast(JsonValue, dict(env_overrides)))
                script += f"{_LAUNCHER_ENV_MARKER}{snapshot}\n"
            fh.write(script)
        os.chmod(path, 0o700)
    except BaseException:
        with suppress(OSError):
            os.unlink(path)
        raise
    return path


def get_backend(type_name: str) -> SandboxBackend:
    """
    Look up a registered :class:`SandboxBackend` by ``type_name``,
    importing the built-in backends on first call.

    Used by the parent-side spawn site
    (:meth:`omnigent.inner.os_env._HelperProcessClient._start_locked`)
    to call :meth:`SandboxBackend.wrap_launcher_argv` before
    ``subprocess.Popen``.

    :param type_name: Backend identifier matching
        :attr:`SandboxBackend.type_name`, e.g. ``"linux_bwrap"``,
        ``"darwin_seatbelt"``, or ``"none"``.
    :returns: The registered backend instance.
    :raises NotImplementedError: If no backend is registered under
        ``type_name``.
    """
    return _get_backend(type_name)


def _get_backend(type_name: str) -> SandboxBackend:
    _ensure_builtin_backends()
    try:
        return _BACKENDS[type_name]
    except KeyError as exc:
        raise NotImplementedError(f"sandbox type '{type_name}' is not implemented") from exc


def _ensure_builtin_backends() -> None:
    if "linux_bwrap" not in _BACKENDS:
        from . import bwrap_sandbox  # noqa: F401
    if "darwin_seatbelt" not in _BACKENDS:
        from . import seatbelt_sandbox  # noqa: F401
    # Windows-only: the backend module touches ctypes.windll, so import it
    # solely on Windows to keep the POSIX import graph clean.
    if os.name == "nt" and "windows_jobobject" not in _BACKENDS:
        from . import windows_jobobject_sandbox  # noqa: F401


def _default_sandbox_for_platform() -> OSEnvSandboxSpec:
    """
    Pick the platform-preferred sandbox backend for the host OS.

    - **Linux**: ``linux_bwrap`` (mount/PID/UTS/IPC namespaces +
      seccomp via the ``bwrap`` binary).
    - **macOS**: ``darwin_seatbelt`` (SBPL via ``sandbox-exec``).
    - **Windows**: ``windows_jobobject`` (Job Object process-tree
      containment + resource limits; no filesystem/network isolation).

    This is a pure *platform* decision — it does **not** probe for the
    backend's binary. The default is resolved at spec **parse** time
    (e.g. :func:`omnigent.inner.loader._parse_os_env_sandbox_spec`
    and :func:`omnigent.spec.parser._parse_os_env_sandbox`) to fill
    in an absent ``type:``; parsing a YAML must not depend on whether
    the host that happens to be loading it has ``bwrap`` installed
    (CI nodes, dev laptops, and the runtime host can all differ).

    Fail-loud is preserved, but at the layer that actually matters:
    when the chosen backend is resolved at **run** time and its binary
    is missing, the backend raises (see
    :meth:`omnigent.inner.bwrap_sandbox.BwrapSandboxBackend.resolve`,
    which errors with an install hint when ``bwrap`` is not on
    ``PATH``). So an agent that omitted ``sandbox.type`` on a host with
    no usable mechanism still fails loudly rather than silently running
    unsandboxed — it just fails when the sandbox is built, not when the
    spec is parsed. The only explicit opt-out remains
    ``os_env.sandbox.type='none'``.

    Spec-self-containment is preserved: a YAML that explicitly
    declares ``sandbox.type: linux_bwrap`` still routes to the bwrap
    backend and errors loudly on macOS (the author asked for it). The
    default fires when ``sandbox:`` is omitted, when its ``type:`` is
    omitted, or when ``type: auto`` is selected explicitly.

    :returns: :class:`OSEnvSandboxSpec` with the OS-appropriate
        ``type``.
    :raises OSError: When the host platform has no sandbox backend at
        all (anything other than Linux, macOS, or Windows). Set
        ``os_env.sandbox.type='none'`` explicitly to run without one.
    """
    if sys.platform.startswith("linux"):
        return OSEnvSandboxSpec(type="linux_bwrap")
    if sys.platform == "darwin":
        return OSEnvSandboxSpec(type="darwin_seatbelt")
    if os.name == "nt":
        return OSEnvSandboxSpec(type="windows_jobobject")
    raise OSError(
        f"No sandbox backend is available on platform {sys.platform!r}. "
        "Set os_env.sandbox.type='none' explicitly to run without a sandbox."
    )


def _resolve_sandbox_type(raw_type: str | None) -> str:
    """Resolve ``auto`` to the platform default and null to disabled."""
    if raw_type is None:
        return "none"
    if raw_type == "auto":
        return _default_sandbox_for_platform().type
    return raw_type


def _project_root() -> Path:
    # File lives at omnigent/inner/sandbox.py; climb two levels to the
    # repo root that hosts `omnigent/` as a package.
    return Path(__file__).resolve().parents[2]


def _encode_json_arg(value: JsonValue) -> str:
    raw = json.dumps(value, separators=(",", ":"), sort_keys=True).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii")


def _decode_json_arg(value: str) -> JsonValue:
    padded = value + "=" * (-len(value) % 4)
    raw = base64.urlsafe_b64decode(padded.encode("ascii"))
    return cast(JsonValue, json.loads(raw.decode("utf-8")))
