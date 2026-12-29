"""
Linux Bubblewrap sandbox backend.

Builds a hermetic mount-namespace view via the ``bwrap`` launcher and
layers a hardened seccomp profile on top once the helper has exec'd
inside the namespace. Selected as the Linux platform default when
the ``bwrap`` binary is on ``PATH`` (see
:func:`omnigent.inner.sandbox._default_sandbox_for_platform`); spec
authors can also pin it explicitly via ``os_env.sandbox.type:
linux_bwrap`` in YAML.

Default view inside the sandbox:

- ``/usr``, ``/lib*``, ``/bin``, ``/sbin`` mounted read-only.
- A small allow-list of ``/etc`` files needed for libc / DNS / TLS
  (``/etc/resolv.conf``, ``/etc/hosts``, ``/etc/nsswitch.conf``,
  ``/etc/passwd``, ``/etc/group``, ``/etc/localtime``,
  ``/etc/ld.so.cache``, ``/etc/ld.so.conf``,
  ``/etc/ld.so.conf.d``, ``/etc/ssl``, ``/etc/ca-certificates``,
  ``/etc/pki``) bound read-only via ``--ro-bind-try``.
- Fresh ``/proc`` (or a bind from vetted outer sandboxes; see
  :func:`_should_bind_host_proc`), ``/dev``, and ``/tmp``.
- Cwd bind-mounted read-only by default; explicit
  ``write_paths: ["."]`` flips it to read-write. Top-level
  dotfiles / dotdirs in cwd are tmpfs-masked unless their name is
  in :data:`_DEFAULT_CWD_ALLOW_HIDDEN` (``.venv`` by default) or
  :attr:`OSEnvSandboxSpec.cwd_allow_hidden`; the explicit ``"*"``
  entry allows every dotpath in trusted roots.
- The per-helper scratch tmpdir created by
  :func:`omnigent.inner.sandbox.create_private_tmpdir` is
  bind-mounted read-write and surfaced via ``$TMPDIR``.
- ``$HOME`` is **never** mounted. ``/root``, ``/var``, and host
  dotfiles never leak.

Hardened seccomp profile applied by :meth:`BwrapSandboxBackend.activate`
inside the helper, on top of ``PR_SET_NO_NEW_PRIVS``:

1. :data:`omnigent.inner._seccomp.BASELINE_DENYLIST_SYSCALLS` — the
   shared k8s/containerd-derived denylist (mount/pivot_root family,
   kernel-module loaders, BPF, kernel keyring, time-setters,
   namespace primitives, plus our own ``ptrace``-family hardening).
2. Argument-filtered ``clone(flags, ...)``: any ``CLONE_NEW*`` bit
   set in arg 0 returns ``EPERM``. ``fork()`` /
   ``pthread_create()`` keep working (they don't set ``CLONE_NEW*``).
3. ``clone3`` denied with ``ENOSYS`` (not ``EPERM``) — the
   ``struct clone_args`` flags live in user memory that seccomp
   can't dereference, so we can't arg-filter ``clone3``. We return
   ``ENOSYS`` because glibc's ``clone_internal`` only falls back to
   the legacy ``clone`` syscall on ``ENOSYS``; returning ``EPERM``
   here makes ``pthread_create`` fail outright on Ubuntu 22.04 +
   glibc 2.34+ (which use ``clone3`` for thread creation), which
   would break the in-helper egress relay thread. Same trade-off
   Flatpak / Snap / Firejail accept.
4. Argument-filtered ``socket(domain, ...)``: an allowlist of
   ``AF_UNIX`` (1), ``AF_INET`` (2), ``AF_INET6`` (10). Every other
   socket family is denied with ``EPERM``. This is future-proof —
   new kernel socket families are blocked by default without code
   changes.
"""

from __future__ import annotations

import ctypes
import errno
import logging
import os
import shutil
import stat
import sys
from collections.abc import Sequence
from dataclasses import dataclass, replace
from pathlib import Path

from ._cwd_scan import MaskedEntry, MaskKind, merge_scan_roots, scan_cwd_mask_entries
from ._seccomp import (
    SCMP_CMP_EQ,
    SCMP_CMP_GE,
    SCMP_CMP_MASKED_EQ,
    SeccompArgFilter,
    SeccompRule,
    apply_baseline_denylist,
    apply_seccomp_filter,
    baseline_denylist_rules,
    export_seccomp_filter,
    scmp_act_errno,
)
from .datamodel import HostWritePathSpec, OSEnvSandboxSpec, OSEnvSpec
from .sandbox import (
    DEFAULT_CWD_ALLOW_HIDDEN,
    HOST_SANDBOX_BACKEND_ENV,
    SandboxBackend,
    SandboxPolicy,
    _check_relative_grant_containment,
    _contained_relative_grant,
    register_backend,
    verify_sandbox_workspace,
)

_LOGGER = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Defaults
# ---------------------------------------------------------------------------

_PR_SET_NO_NEW_PRIVS = 38

# Top-level cwd dotfiles allowed through by default when the spec
# doesn't override ``cwd_allow_hidden``.
_DEFAULT_CWD_ALLOW_HIDDEN = DEFAULT_CWD_ALLOW_HIDDEN

# Read-only directory binds that make the standard Linux toolchain
# usable inside the sandbox (libc, dynamic linker, system Python and
# friends). Each is emitted as ``--ro-bind-try`` so missing entries
# (e.g. /sbin on systemd merged-/usr distros) don't fail the spawn.
_DEFAULT_RO_DIRS = (
    "/usr",
    "/lib",
    "/lib64",
    "/lib32",
    "/bin",
    "/sbin",
)

# Read-only file binds for the minimal /etc files libc, DNS, the
# dynamic linker, and TLS clients reach for. Bind individual files
# (not /etc/) so /etc/shadow, /etc/sudoers, /etc/cron*, etc. are
# never visible inside the sandbox.
_DEFAULT_ETC_FILES = (
    "/etc/resolv.conf",
    "/etc/hosts",
    "/etc/nsswitch.conf",
    "/etc/passwd",
    "/etc/group",
    "/etc/localtime",
    "/etc/ld.so.cache",
    "/etc/ld.so.conf",
)

# Read-only directory binds for the multi-file /etc subtrees — linker
# search paths, TLS trust stores, and the update-alternatives symlink
# hub (so generic names like awk/python3/editor resolve through
# /etc/alternatives to their real binaries under the mounted /usr).
# Bound as directories so host-side changes stay transparent inside
# the sandbox.
_DEFAULT_ETC_DIRS = (
    "/etc/ld.so.conf.d",
    "/etc/ssl",
    "/etc/ca-certificates",
    "/etc/pki",
    "/etc/alternatives",
)

# Linux ``CLONE_NEW*`` flag bits. Any of these set in arg 0 of
# ``clone()`` would create a fresh namespace — the canonical user-
# namespace privilege-escalation pattern out of bwrap-style sandboxes.
# Defined here (instead of relying on a header import) because Python
# doesn't expose them in ``os`` and we don't want a libc lookup at
# activation time.
_CLONE_NEWNS = 0x00020000
_CLONE_NEWCGROUP = 0x02000000
_CLONE_NEWUTS = 0x04000000
_CLONE_NEWIPC = 0x08000000
_CLONE_NEWUSER = 0x10000000
_CLONE_NEWPID = 0x20000000
_CLONE_NEWNET = 0x40000000

_CLONE_NEW_FLAG_BITS = (
    _CLONE_NEWNS,
    _CLONE_NEWCGROUP,
    _CLONE_NEWUTS,
    _CLONE_NEWIPC,
    _CLONE_NEWUSER,
    _CLONE_NEWPID,
    _CLONE_NEWNET,
)

# Socket families the helper is allowed to create. Everything else is
# denied with EPERM. Numeric values are inlined so the activation path
# never imports ``socket`` (which on import opens netlink sockets on
# some platforms — pointless work inside a hardened helper).
#
# References: ``include/linux/socket.h`` in the Linux source tree.
_ALLOWED_SOCKET_FAMILIES = (
    1,  # AF_UNIX  — local IPC
    2,  # AF_INET  — IPv4
    10,  # AF_INET6 — IPv6
)


# ---------------------------------------------------------------------------
# Nested-sandbox /proc handling
# ---------------------------------------------------------------------------

# Vetted outer sandboxes; see _should_bind_host_proc for isolation requirements.
_PROC_BIND_HOST_BACKENDS: frozenset[str] = frozenset({"lakebox", "phoenix-kubernetes"})

# Marker directory the Lakebox runtime seeds inside every
# microVM. Used to autodetect lakebox when the launcher hasn't declared the
# backend via :data:`HOST_SANDBOX_BACKEND_ENV`.
_LAKEBOX_MARKER = Path("/run/lakebox")


def _detect_host_sandbox_backend() -> str | None:
    """
    Identify the outer sandbox backend this host process runs under.

    Prefers the explicit ``OMNIGENT_HOST_SANDBOX_BACKEND`` env var (set by
    the launcher that provisioned this host); otherwise falls back to
    lakebox autodetection via the :data:`_LAKEBOX_MARKER` directory. Runs
    in the host/parent process — never inside the agent's sandbox — so the
    signals it reads cannot be forged from within the sandbox.

    :returns: Lower-cased backend name (e.g. ``"lakebox"``), or ``None``
        when the host is not running under a recognised outer sandbox.
    """
    declared = os.environ.get(HOST_SANDBOX_BACKEND_ENV)
    if declared and declared.strip():
        return declared.strip().lower()
    try:
        if _LAKEBOX_MARKER.is_dir():
            return "lakebox"
    except OSError:
        # A stat() failure on the marker (permissions, a racing unmount)
        # is not fatal: fall through to "no recognised backend" and keep
        # the fresh-proc default rather than the proc-bind downgrade.
        _LOGGER.debug("lakebox marker probe failed for %s", _LAKEBOX_MARKER, exc_info=True)
    return None


def _should_bind_host_proc() -> bool:
    """
    Whether the bwrap wrap should bind the existing ``/proc`` instead of
    mounting a fresh procfs.

    ``True`` only when the host runs under an outer sandbox backend in
    :data:`_PROC_BIND_HOST_BACKENDS`. On every other host
    the fresh-proc mount is kept, so ordinary hosts — and their fail-closed
    behaviour when a fresh procfs mount is denied — are unchanged.

    Binding outer ``/proc`` exposes its world-readable process metadata.
    The user namespace still blocks ptrace-gated files, and ``--unshare-pid``
    contains signalling, but callers must still provide an isolated,
    single-tenant outer PID namespace. Phoenix must disable ``hostPID`` and
    ``shareProcessNamespace``.

    :returns: ``True`` to emit ``--bind /proc /proc``; ``False`` to emit
        ``--proc /proc``.
    """
    return _detect_host_sandbox_backend() in _PROC_BIND_HOST_BACKENDS


# ---------------------------------------------------------------------------
# Backend
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class BwrapRequestFds:
    """Caller-owned info pipe and two distinct empty program files for one request."""

    info_fd: int
    baseline_fd: int
    hardening_fd: int

    def __post_init__(self) -> None:
        descriptors = (self.info_fd, self.baseline_fd, self.hardening_fd)
        if len(set(descriptors)) != 3 or any(
            not 0 <= descriptor <= 2_147_483_647 for descriptor in descriptors
        ):
            raise ValueError("Request launcher requires three distinct C file descriptors")


class BwrapSandboxBackend(SandboxBackend):
    """
    Bubblewrap-based sandbox backend.

    Resolves a :class:`SandboxPolicy` from an :class:`OSEnvSpec`,
    builds the ``bwrap`` argv at spawn time
    (:meth:`wrap_launcher_argv`), and applies the hardened seccomp
    profile inside the helper subprocess once it has exec'd
    (:meth:`activate`).

    Stateless: a single shared instance is registered with the
    sandbox registry at module import time.
    """

    type_name = "linux_bwrap"

    def resolve(self, spec: OSEnvSpec, cwd: Path) -> SandboxPolicy:
        """
        Build a :class:`SandboxPolicy` for the bwrap backend.

        Three resolver behaviors specific to this backend:

        - ``write_paths`` defaults to **empty** — cwd is read-only
          unless the spec sets ``write_paths: ["."]`` explicitly.
        - ``cwd_allow_hidden`` falls back to
          :data:`_DEFAULT_CWD_ALLOW_HIDDEN` when the spec doesn't
          declare one.
        - The bwrap binary must be on ``PATH`` or the resolver fails
          loud with an install hint — no silent fallback.

        :param spec: The agent's :class:`OSEnvSpec`. ``spec.sandbox``
            is read for backend tunables; the rest of the spec is
            unused by this backend.
        :param cwd: Effective working directory of the helper, e.g.
            the project root. Used to resolve relative entries in
            ``read_paths`` / ``write_paths`` / ``write_files``.
        :returns: A populated :class:`SandboxPolicy` ready to be
            consumed by :meth:`wrap_launcher_argv` and
            :meth:`activate`.
        :raises OSError: If the host is not Linux or the ``bwrap``
            binary cannot be located.
        """
        sandbox_spec = spec.sandbox or OSEnvSandboxSpec(type=self.type_name)

        if os.name != "posix" or not sys.platform.startswith("linux"):
            raise OSError(
                "linux_bwrap sandbox is only available on Linux. "
                "Configure os_env.sandbox.type='none' on other OSes."
            )
        if shutil.which("bwrap") is None:
            if any(grant.copy_on_write for grant in sandbox_spec.write_path_specs):
                from omnigent.sandbox.copy_on_write import copy_on_write_startup_error

                raise copy_on_write_startup_error(
                    "bwrap was not found on PATH; install Bubblewrap 0.11+"
                )
            raise OSError(
                "linux_bwrap sandbox requires the 'bwrap' binary on PATH. "
                "Install bubblewrap (e.g. `apt install bubblewrap` or "
                "`dnf install bubblewrap`), or set os_env.sandbox.type to "
                "'none' to disable sandboxing."
            )

        read_roots: list[Path] | None = None
        if sandbox_spec.read_paths is not None:
            read_roots = [_resolve_grant(cwd, root) for root in sandbox_spec.read_paths]

        # Bwrap-specific default: cwd is RO unless the spec opts in.
        # Empty default honors the "no surprise writes" contract from
        # the design plan — agents that need an editable project tree
        # opt in via ``write_paths: ["."]``.
        resolved_grants = [
            (_resolve_grant(cwd, grant.path), grant) for grant in sandbox_spec.write_path_specs
        ]
        authored_roots = {
            path for path, grant in resolved_grants if not isinstance(grant, HostWritePathSpec)
        }
        # A host grant for a directory the spec already grants keeps the authored mode,
        # e.g. copy_on_write; host grants inside a copy_on_write root still fail below.
        write_grants = [
            (path, grant.copy_on_write)
            for path, grant in resolved_grants
            if not (isinstance(grant, HostWritePathSpec) and path in authored_roots)
        ]
        write_roots = [path for path, _ in write_grants]
        write_files = [_resolve_grant(cwd, path) for path in sandbox_spec.write_files or []]
        copy_on_write_roots = sorted({path for path, disposable in write_grants if disposable})
        for root in copy_on_write_roots:
            if not root.is_dir():
                raise ValueError(f"copy_on_write requires an existing directory: {root}")
            for other, disposable in write_grants:
                if not disposable and (other == root or root in other.parents):
                    raise ValueError(
                        f"Persistent write path {other} overlaps copy_on_write path {root}"
                    )
            if any(other != root and other in root.parents for other in copy_on_write_roots):
                raise ValueError("Nested copy_on_write paths are not supported")
            for file in write_files:
                if file == root or root in file.parents:
                    raise ValueError("write_files cannot override a copy_on_write path")

        cwd_allow_hidden = (
            list(sandbox_spec.cwd_allow_hidden)
            if sandbox_spec.cwd_allow_hidden is not None
            else list(_DEFAULT_CWD_ALLOW_HIDDEN)
        )
        if ".git" in cwd_allow_hidden or "*" in cwd_allow_hidden:
            _LOGGER.warning(
                "linux_bwrap: cwd_allow_hidden grants the agent access to .git "
                "in sandbox roots; audit whether the agent actually needs it."
            )

        mask_paths = (
            [_resolve_root(cwd, path) for path in sandbox_spec.mask_paths]
            if sandbox_spec.mask_paths
            else None
        )

        return SandboxPolicy(
            copy_on_write_roots=copy_on_write_roots or None,
            backend_type=self.type_name,
            active=True,
            read_roots=read_roots,
            write_roots=write_roots,
            write_files=write_files,
            allow_network=sandbox_spec.allow_network,
            cwd_allow_hidden=cwd_allow_hidden,
            cwd_hidden_scan_max_entries=sandbox_spec.cwd_hidden_scan_max_entries,
            cwd_hidden_scan_overflow=sandbox_spec.cwd_hidden_scan_overflow,
            cwd_hidden_scan_recursive=sandbox_spec.cwd_hidden_scan_recursive,
            mask_paths=mask_paths,
            env_passthrough=(
                list(sandbox_spec.env_passthrough)
                if sandbox_spec.env_passthrough is not None
                else None
            ),
            credential_proxy=sandbox_spec.credential_proxy,
            git_ssh=sandbox_spec.git_ssh,
            tcp_egress=sandbox_spec.tcp_egress,
        )

    def launch_fingerprint(
        self,
        argv: list[str],
        policy: SandboxPolicy,
        cwd: Path,
        chdir: Path | None = None,
    ) -> object:
        """Return mask and bind identities, including regular-file mask change times.

        A mount stays on the entry it covered, so a masked entry, granted
        root or intervening mask ancestor replaced on the host must force
        a relaunch. Framework scratch roots are per-launch and excluded.
        """
        del chdir
        cwd_resolved = cwd.resolve(strict=False)
        masks = _dotfile_and_symlink_mask_args(
            cwd_resolved,
            policy.cwd_allow_hidden if policy.cwd_allow_hidden is not None else [],
            policy,
            argv=argv,
        )
        masks += _socket_mask_args(policy)
        skip = set(policy.mask_scan_skip_roots or [])
        granted = [
            cwd_resolved,
            *(policy.read_roots or []),
            *(root for root in policy.write_roots if root not in skip),
            *policy.write_files,
            *_default_readonly_bind_sources(),
        ]
        roots = [
            _path_identity(
                root,
                follow_symlinks=True,
                # The merged /etc/hosts overlay is a launch-time snapshot, so track content edits.
                track_file_changes=(
                    policy.tcp_egress_hosts_path is not None and str(root) == "/etc/hosts"
                ),
            )
            for root in granted
        ]
        interpreter_binds = _ensure_executable_visible(argv, cwd_resolved)
        interpreter_binds += _interpreter_reexpose_after_mask(argv, _tmpfs_mask_dirs(masks))
        return (
            masks,
            _mount_target_identities(masks, granted),
            roots,
            interpreter_binds,
            _mount_target_identities(interpreter_binds, granted),
        )

    def wrap_launcher_argv(
        self,
        argv: list[str],
        policy: SandboxPolicy,
        cwd: Path,
        chdir: Path | None = None,
        target: str | None = None,
        *,
        _request_fds: BwrapRequestFds | None = None,
    ) -> list[str]:
        """
        Build the ``bwrap`` argv that wraps *argv* with the hermetic
        sandbox view described in this module's docstring.

        :param argv: The unwrapped helper command, typically
            ``[sys.executable, "-m", "omnigent.inner.os_env",
            "helper", "<encoded>"]``.
        :param policy: The :class:`SandboxPolicy` produced by
            :meth:`resolve`, possibly augmented by
            :func:`omnigent.inner.sandbox.with_additional_write_roots`
            (the parent adds the per-helper scratch tmpdir there
            before calling this).
        :param cwd: Workspace directory exposed to the helper. Bound
            read-only (or read-write if a ``write_root`` matches it)
            at its real absolute path, and walked for the dotfile /
            escaping-symlink mask. Always exposed regardless of
            *chdir* so the agent can reach project files via absolute
            paths even when the helper starts elsewhere.
        :param chdir: Optional separate target for ``--chdir``. When
            ``None`` (the default), the helper starts in *cwd*. When
            set — typically to the per-helper scratch tmpdir for
            ``OSEnvSpec.start_in_scratch`` — the helper starts there
            instead while *cwd* stays bound for reads.
        :param target: Absolute path to the binary that the launcher
            will exec as its final target after the re-exec (e.g. the
            ``claude`` CLI installed under ``node_modules/.bin/``).
            When set and the path lives outside the default mounts,
            :func:`_ensure_executable_visible` is called for it so
            its directory chain is bind-mounted into the namespace —
            the same treatment ``argv[0]`` (the Python interpreter)
            already receives.  ``None`` when the target is already
            reachable via the standard mounts.
        :param _request_fds: Internal request-init mode. The caller owns
            the info pipe and two empty, rewound program files, and must
            retain the init and launcher lifetimes before admitting work.
        :returns: A complete ``bwrap`` argv ready for
            ``subprocess.Popen`` — never an empty list.

        Environment containment is deliberately NOT done here with
        ``--clearenv`` / ``--setenv``: values embedded in the bwrap
        argv are world-readable via ``/proc/<pid>/cmdline`` for the
        sandbox's lifetime, which would leak spec-granted secrets to
        every host process. The child instead inherits the spawner's
        already-filtered environment, enforced by the
        ``SandboxPolicy.spawn_env_allowlist`` prune in
        :func:`omnigent.inner.sandbox.run_launcher`.
        """
        verify_sandbox_workspace(policy, cwd)
        if _request_fds is not None:
            if not policy.active or policy.backend_type != self.type_name:
                raise ValueError("Request init requires an active linux_bwrap policy")
            program_fds = (_request_fds.baseline_fd, _request_fds.hardening_fd)
            program_files = [os.fstat(descriptor) for descriptor in program_fds]
            if len({(file.st_dev, file.st_ino) for file in program_files}) != 2:
                raise ValueError("Request filters require distinct program files")
            if any(
                not stat.S_ISREG(file.st_mode)
                or file.st_size != 0
                or os.lseek(descriptor, 0, os.SEEK_CUR) != 0
                for descriptor, file in zip(program_fds, program_files, strict=True)
            ):
                raise ValueError("Request filters require empty, rewound regular files")
            export_seccomp_filter(baseline_denylist_rules(), _request_fds.baseline_fd)
            os.lseek(_request_fds.baseline_fd, 0, os.SEEK_SET)
            export_seccomp_filter(_bwrap_extra_seccomp_rules(), _request_fds.hardening_fd)
            os.lseek(_request_fds.hardening_fd, 0, os.SEEK_SET)

        policy = self.prepare_launcher_policy(policy)
        needs_tcp_broker = bool(
            policy.tcp_egress
            or policy.tcp_egress_hosts_path is not None
            or policy.tcp_egress_loopback_bindings
        )
        if needs_tcp_broker and policy.tcp_egress_socket_path is None:
            raise ValueError("tcp_egress requires its parent broker before sandbox launch")
        hosts_overlay: Path | None = None
        if policy.tcp_egress_hosts_path is not None:
            hosts_overlay = Path(policy.tcp_egress_hosts_path)
            if not hosts_overlay.is_absolute():
                raise ValueError("tcp_egress_hosts_path must be an absolute path")
            resolved_hosts = hosts_overlay.resolve(strict=False)
            for write_root in policy.write_roots:
                if resolved_hosts.is_relative_to(write_root.resolve(strict=False)):
                    raise ValueError("tcp_egress_hosts_path must stay outside sandbox write roots")
        cwd_resolved = cwd.resolve(strict=False)
        chdir_target = chdir.resolve(strict=False) if chdir is not None else cwd_resolved
        bwrap_args: list[str] = ["bwrap"]

        for path in _default_readonly_bind_sources():
            if path == "/etc/hosts" and hosts_overlay is not None:
                continue
            bwrap_args += ["--ro-bind-try", path, path]

        # Fresh procfs by default; bind outer /proc where nested sandboxes deny
        # the mount. Bwrap supplies a minimal /dev and private /tmp.
        if policy.bind_host_proc:
            bwrap_args += ["--bind", "/proc", "/proc"]
        else:
            bwrap_args += ["--proc", "/proc"]
        bwrap_args += [
            "--dev",
            "/dev",
            "--tmpfs",
            "/tmp",
        ]

        # Make sure argv[0] (the helper interpreter) is reachable inside
        # the sandbox even when it lives outside the default mounts —
        # e.g. a pyenv install under ``$HOME/.pyenv``.
        bwrap_args += _ensure_executable_visible(argv, cwd_resolved)

        # Make sure the final target binary (e.g. the claude CLI at
        # node_modules/.bin/claude) is also reachable.  The launcher
        # re-execs itself into the bwrap namespace and then runs the
        # target via subprocess.run — without this bind the target's
        # directory is invisible inside the namespace and the exec
        # fails with FileNotFoundError.
        if target is not None:
            bwrap_args += _ensure_executable_visible([target], cwd_resolved)

        # Extra read roots beyond the default toolchain bind set. These
        # mounts precede write grants because bwrap resolves overlaps by
        # letting the last mount win.
        if policy.read_roots is not None:
            for root in policy.read_roots:
                # Read roots only expand visibility; they never restrict an
                # overlapping cwd or explicit write grant.
                if _is_same_path(root, cwd_resolved) or any(
                    _is_same_path(root, write_root) for write_root in policy.write_roots
                ):
                    continue
                bwrap_args += ["--ro-bind-try", str(root), str(root)]

        # cwd bind: writable iff a write_root resolves to cwd.
        cwd_writable = any(_is_same_path(root, cwd_resolved) for root in policy.write_roots)
        bwrap_args += [
            "--bind" if cwd_writable else "--ro-bind",
            str(cwd_resolved),
            str(cwd_resolved),
        ]

        # Additional write roots; cwd was bound above.
        self.prepare_launcher_filesystem(policy, cwd_resolved)
        for root in policy.write_roots:
            if _is_same_path(root, cwd_resolved):
                continue
            bwrap_args += ["--bind-try", str(root), str(root)]

        # Per-file write grants. ``--bind-try`` with a file source
        # creates a file-to-file bind mount; the parent dir must
        # already exist inside the sandbox view (typically because the
        # caller also added the parent to read_paths or write_paths).
        for fpath in policy.write_files:
            bwrap_args += ["--bind-try", str(fpath), str(fpath)]

        if hosts_overlay is not None:
            # Bind after read_roots, cwd, and write grants so grants covering /etc or /etc/hosts
            # cannot shadow the redirect overlay; --ro-bind fails closed if the source is missing.
            bwrap_args += ["--ro-bind", str(hosts_overlay), "/etc/hosts"]

        # Read-only entries inside a write grant; emitted after it so they win.
        for path in policy.read_only_paths or []:
            bwrap_args += ["--ro-bind", str(path), str(path)]

        # Mask dotfiles anywhere under cwd OR under any ``read_paths`` /
        # ``write_paths`` root that aren't on the allowlist, plus any
        # symlink (at any depth) whose target escapes the sandbox mount set
        # (host-relative dereference defense). The walker prunes at
        # masked dot-directories so ``.git/objects`` etc. don't count
        # toward the cap.
        #
        # Mask emission MUST come AFTER the cwd / write_paths /
        # read_paths binds above: bwrap mount semantics layer later
        # mounts ON TOP of earlier ones, so a ``--tmpfs <root>/.aws``
        # emitted before ``--ro-bind-try <root>`` would be shadowed
        # by the read_paths bind and the helper would silently see
        # the host's ``.aws/`` content. Emitting the mask last keeps
        # the deny-wins guarantee on Linux regardless of how many
        # broader binds the policy stacks underneath.
        mask_args = _dotfile_and_symlink_mask_args(
            cwd_resolved,
            policy.cwd_allow_hidden if policy.cwd_allow_hidden is not None else [],
            policy,
            argv=argv,
        )
        bwrap_args.extend(mask_args)

        # Re-expose the helper interpreter (and target) if the dotfile
        # mask above hid it. This happens when cwd is an ancestor of an
        # interpreter that lives under a hidden dir (e.g. a uv-tool
        # install under ``~/.local``): the cwd bind nominally covers it
        # so no explicit bind was emitted, but the ``--tmpfs`` mask —
        # emitted last to win over broad binds — then hides it. These
        # binds come AFTER the mask so they win right back, scoped to
        # exactly the interpreter subtree.
        masked_dirs = _tmpfs_mask_dirs(mask_args)
        reexpose = _interpreter_reexpose_after_mask(argv, masked_dirs)
        if target is not None:
            reexpose += _interpreter_reexpose_after_mask([target], masked_dirs)
        seen_reexpose: set[tuple[str, str]] = set()
        for i in range(0, len(reexpose) - 2, 3):
            key = (reexpose[i + 1], reexpose[i + 2])
            if key in seen_reexpose:
                continue
            seen_reexpose.add(key)
            bwrap_args.extend(reexpose[i : i + 3])

        # AF_UNIX control-socket masks. A denied socket
        # (e.g. the managed tmux control socket) lives inside a bound
        # write root — the instance ``private_dir`` — so the helper can
        # otherwise reach it and ``connect(2)`` to the unsandboxed tmux
        # server, whose ``run-shell`` would execute outside the sandbox.
        # Overlay ``/dev/null`` onto each socket path so the helper sees
        # a character device, not a socket, and ``connect`` fails. The
        # host (which manages the server) keeps the real socket — the
        # mask only exists inside the helper's mount namespace. Emitted
        # AFTER the write-root binds so it is the last mount and wins
        # (same deny-wins ordering as the dotfile mask above).
        bwrap_args.extend(_socket_mask_args(policy))

        # Set $TMPDIR (and friends) to the first write_root that lives
        # under the system temp dir — the parent's
        # ``set_temp_env`` already pointed the host env at the same
        # path, but bwrap doesn't carry parent env vars across
        # ``--unshare-*`` boundaries reliably, so re-emit them.
        scratch = _scratch_tmpdir(policy.write_roots)
        if scratch is not None:
            for env_var in ("TMPDIR", "TMP", "TEMP", "TEMPDIR"):
                bwrap_args += ["--setenv", env_var, str(scratch)]

        # Isolate the network namespace when networking is disabled OR
        # when egress rules are active (hard enforcement — the helper
        # has no direct internet; only the relay->proxy path works).
        if (
            not policy.allow_network
            or policy.egress_relay_port is not None
            or policy.git_ssh_socket_path is not None
            or policy.tcp_egress_socket_path is not None
        ):
            bwrap_args.append("--unshare-net")

        if _request_fds is not None:
            bwrap_args += [
                "--as-pid-1",
                "--info-fd",
                str(_request_fds.info_fd),
                "--add-seccomp-fd",
                str(_request_fds.baseline_fd),
                "--add-seccomp-fd",
                str(_request_fds.hardening_fd),
            ]

        # Namespacing + lifecycle hardening.
        # - ``--unshare-pid``: the helper sees only its own process tree.
        # - ``--unshare-uts``: hostname/domain isolation.
        # - ``--unshare-ipc``: isolate SysV IPC and POSIX message queues.
        # - ``--die-with-parent``: kernel kills the helper if the parent
        #   crashes (no orphan helpers left running on the host).
        # - ``--new-session``: run the helper in its own session so a
        #   misbehaving signal handler can't reach the parent's TTY.
        bwrap_args += [
            "--unshare-pid",
            "--unshare-uts",
            "--unshare-ipc",
            "--die-with-parent",
            "--new-session",
            "--chdir",
            str(chdir_target),
            "--",
        ]
        if policy.credential_source_paths:
            bind_flags = {"--bind", "--bind-try", "--ro-bind", "--ro-bind-try"}
            for index, argument in enumerate(bwrap_args[:-2]):
                if argument not in bind_flags:
                    continue
                mounted_source = Path(bwrap_args[index + 1]).resolve()
                if any(
                    path.is_relative_to(mounted_source) for path in policy.credential_source_paths
                ):
                    raise ValueError("credential source must stay outside sandbox-visible mounts")
        bwrap_args.extend(argv)
        if policy.copy_on_write_roots:
            from omnigent.sandbox.copy_on_write import wrap_shared_namespace

            return wrap_shared_namespace(bwrap_args, policy)
        return bwrap_args

    def prepare_launcher_policy(self, policy: SandboxPolicy) -> SandboxPolicy:
        """Resolve the proc mount on the machine building the bwrap argv."""
        if policy.bind_host_proc is not None:
            return policy
        return replace(policy, bind_host_proc=_should_bind_host_proc())

    def prepare_launcher_filesystem(self, policy: SandboxPolicy, cwd: Path) -> None:
        """Create missing approved write roots so their bind identities are stable."""
        for root in policy.write_roots:
            if _is_same_path(root, cwd):
                continue
            if not root.exists():
                try:
                    root.mkdir(parents=True, exist_ok=True)
                    created_mode = root.stat().st_mode & 0o777
                except OSError as exc:
                    _LOGGER.warning(
                        "linux_bwrap: write_paths root %s does not exist on "
                        "the host and could not be created (%s); the write "
                        "grant for this path will have no effect",
                        root,
                        exc,
                    )
                else:
                    _LOGGER.warning(
                        "linux_bwrap: write_paths root %s did not exist on "
                        "the host, created it (permissions %s) so the "
                        "granted write access takes effect instead of "
                        "silently binding to nothing",
                        root,
                        oct(created_mode),
                    )

    def activate(self, policy: SandboxPolicy) -> None:
        """
        Apply the in-helper hardening: ``PR_SET_NO_NEW_PRIVS`` plus
        the two seccomp filters described at the top of this module.

        Bwrap already sets ``PR_SET_NO_NEW_PRIVS`` for the helper
        (it's how non-setuid bwrap installs run unprivileged user
        namespaces), but we re-set it here for defense in depth — the
        prctl is idempotent and cheap, and an explicit call documents
        the seccomp prerequisite.

        Two seccomp filters are loaded back-to-back (the kernel ANDs
        them):

        1. The shared k8s-derived baseline via
           :func:`omnigent.inner._seccomp.apply_baseline_denylist`.
        2. The bwrap-specific argument-filtered hardening built by
           :func:`_bwrap_extra_seccomp_rules` (clone-with-CLONE_NEW*
           mask, clone3 deny, socket family allowlist).

        After seccomp, if the policy carries egress relay config or
        ``tcp_egress_loopback_bindings``, background TCP-to-Unix relay
        daemons are started inside the sandbox's private network namespace.

        :param policy: The :class:`SandboxPolicy` for this helper.
            Consulted for :attr:`egress_relay_port`, :attr:`egress_socket_path`,
            :attr:`tcp_egress_socket_path`, and
            :attr:`tcp_egress_loopback_bindings` to conditionally start the
            in-namespace relays.
        """
        _set_no_new_privs()
        apply_baseline_denylist()
        apply_seccomp_filter(_bwrap_extra_seccomp_rules())

        if policy.egress_relay_port is not None and policy.egress_socket_path is not None:
            from omnigent.inner.egress.relay import start_relay

            # Under bwrap the helper runs in its own network namespace
            # so port collisions with host processes are impossible —
            # the bind always succeeds and the relay listens on a
            # private loopback. We still rely on
            # :func:`start_relay`'s fail-loud bind contract so that
            # any unexpected condition (e.g. seccomp denying socket)
            # aborts the helper rather than running with no egress
            # enforcement.
            start_relay(
                policy.egress_relay_port,
                policy.egress_socket_path,
            )

        if policy.tcp_egress_loopback_bindings:
            if policy.tcp_egress_socket_path is None:
                raise ValueError("tcp_egress loopback relay requires its parent broker socket")
            from omnigent.inner.tcp_egress_wire import TOKEN_ENV, start_tcp_egress_relays

            # Helper and terminal launches do not prune TOKEN_ENV from the sandbox environment.
            token = os.environ.get(TOKEN_ENV)
            if not token:
                raise OSError("TCP egress loopback relay requires broker authentication token")
            # Daemon thread stays alive for the sandbox process lifetime, matching egress/relay.py.
            handle = start_tcp_egress_relays(
                policy.tcp_egress_loopback_bindings,
                policy.tcp_egress_socket_path,
                token,
            )
            handle.wait_ready()


# ---------------------------------------------------------------------------
# Internals
# ---------------------------------------------------------------------------


def _bwrap_extra_seccomp_rules() -> list[SeccompRule]:
    """
    Build the bwrap-specific argument-filtered seccomp rules layered
    on top of :func:`omnigent.inner._seccomp.apply_baseline_denylist`.

    Three rule families, all returning ``EPERM`` against the default
    ``SCMP_ACT_ALLOW``:

    1. ``clone(flags, ...)`` denied when any ``CLONE_NEW*`` bit is set
       (one rule per bit, matched with ``SCMP_CMP_MASKED_EQ``).
       ``fork()`` and ``pthread_create()`` keep working — they don't
       set ``CLONE_NEW*``.
    2. ``clone3`` denied with ``ENOSYS``. ``struct clone_args`` lives
       in user memory that seccomp can't dereference, so we can't
       arg-filter it. We return ``ENOSYS`` (not ``EPERM``) because
       glibc's ``clone_internal`` only falls back to legacy ``clone``
       on ``ENOSYS`` — returning ``EPERM`` propagates up and breaks
       ``pthread_create`` on glibc 2.34+ (Ubuntu 22.04+), which uses
       ``clone3`` for thread creation. The fallback to legacy
       ``clone`` is still caught by rule 1 if the spawn carries a
       ``CLONE_NEW*`` bit, so namespace-creation is still blocked.
    3. ``socket(domain, ...)`` denied for all families NOT in
       :data:`_ALLOWED_SOCKET_FAMILIES`. Uses range-based deny rules:
       deny ``AF_UNSPEC`` (0), deny families 3–9 (gap between
       ``AF_INET`` and ``AF_INET6``), and deny ``>= 11`` via
       ``SCMP_CMP_GE`` — catching all current and future families
       above ``AF_INET6`` without code changes.

    These rules are bwrap-specific because (a) bwrap already set up a
    fresh PID/UTS/IPC namespace so blocking nested namespace creation
    is a true defense-in-depth layer rather than a workload break,
    and (b) the bwrap helper has no legitimate use for raw netlink
    or packet sockets. The shared baseline does not include them so
    other backends can adopt the baseline without inheriting this
    extra restriction.

    :returns: The flattened list of :class:`SeccompRule` ready for
        :func:`apply_seccomp_filter`.
    """
    deny = scmp_act_errno(errno.EPERM)
    # ``clone3`` is denied with ``ENOSYS`` (not ``EPERM``) so glibc's
    # ``clone_internal`` falls back to the legacy ``clone`` syscall,
    # which IS arg-filtered above. Returning ``EPERM`` here would
    # break ``pthread_create`` outright on glibc 2.34+ (Ubuntu
    # 22.04+ uses ``clone3`` for thread creation, and the glibc
    # fallback path triggers only on ``ENOSYS``). The in-helper
    # egress relay thread depends on ``pthread_create`` succeeding.
    deny_clone3 = scmp_act_errno(errno.ENOSYS)
    rules: list[SeccompRule] = []

    for bit in _CLONE_NEW_FLAG_BITS:
        rules.append(
            SeccompRule(
                syscall="clone",
                action=deny,
                arg_filters=(
                    SeccompArgFilter(
                        arg=0,
                        op=SCMP_CMP_MASKED_EQ,
                        datum_a=bit,
                        datum_b=bit,
                    ),
                ),
            )
        )

    rules.append(SeccompRule(syscall="clone3", action=deny_clone3))

    # Socket allowlist: deny everything NOT in _ALLOWED_SOCKET_FAMILIES.
    # We can't use a blanket deny + ALLOW holes (libseccomp rejects
    # ALLOW rules when default_action is ALLOW). Instead we deny the
    # complement using ranges:
    #   - AF_UNSPEC (0): denied individually
    #   - Families 3..9: denied individually (gap between AF_INET and AF_INET6)
    #   - Families >= 11: denied via SCMP_CMP_GE (catches all future families)
    _AF_UNSPEC = 0
    _FIRST_GAP_START = 3  # first family between AF_INET(2) and AF_INET6(10)
    _FIRST_GAP_END = 9
    _ABOVE_INET6 = 11  # first family after AF_INET6(10)

    rules.append(
        SeccompRule(
            syscall="socket",
            action=deny,
            arg_filters=(SeccompArgFilter(arg=0, op=SCMP_CMP_EQ, datum_a=_AF_UNSPEC),),
        )
    )
    for family in range(_FIRST_GAP_START, _FIRST_GAP_END + 1):
        rules.append(
            SeccompRule(
                syscall="socket",
                action=deny,
                arg_filters=(SeccompArgFilter(arg=0, op=SCMP_CMP_EQ, datum_a=family),),
            )
        )
    rules.append(
        SeccompRule(
            syscall="socket",
            action=deny,
            arg_filters=(SeccompArgFilter(arg=0, op=SCMP_CMP_GE, datum_a=_ABOVE_INET6),),
        )
    )

    return rules


def _set_no_new_privs() -> None:
    """
    Set ``PR_SET_NO_NEW_PRIVS`` on the current process via libc
    ``prctl``.

    Idempotent — bwrap already does this for the helper, but applying
    it explicitly here documents the seccomp prerequisite (the kernel
    refuses ``seccomp_load`` without ``CAP_SYS_ADMIN`` unless
    ``NO_NEW_PRIVS`` is set).

    :raises OSError: If ``prctl`` returns non-zero.
    """
    libc = ctypes.CDLL(None, use_errno=True)
    rc = libc.prctl(_PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0)
    if rc != 0:
        err = ctypes.get_errno()
        raise OSError(err, f"prctl(PR_SET_NO_NEW_PRIVS) failed: {os.strerror(err)}")


def _resolve_root(cwd: Path, root: str) -> Path:
    """
    Resolve a spec-supplied path string against *cwd*, expanding
    only ``~`` (NOT ``$VAR``) and normalising relative entries.

    H4 (security): ``os.path.expandvars`` is intentionally NOT
    applied to the spec string. Expanding environment variables
    against the parent's env at resolve-time turned the env into a
    sandbox-widening lever — an attacker who can influence
    ``$HOME`` / ``$XDG_DATA_HOME`` / ``$LOG_DIR`` (via a parent
    shell, MCP server, supervisor agent, or unaudited spec
    templating) could rewrite ``read_paths: ['$LOG_DIR/audit']``
    into ``read_paths: ['/']`` and silently widen the sandbox to
    the whole filesystem. Spec authors should write literal paths
    or ``~`` and let the operator audit them; ``$`` in a spec is
    now warned about so over-broad expansions stand out in logs.
    See :data:`omnigent.inner.seatbelt_sandbox._resolve_root`
    for the parallel hardening on the macOS backend.

    :param cwd: The agent's effective working directory; relative
        paths in the spec are resolved against it.
    :param root: The raw path string from the YAML spec, e.g.
        ``"."``, ``"src"``, ``"~/projects"``, or ``"/etc"``.
    :returns: An absolute, normalized :class:`Path` (without strict
        existence check — the caller may bind a path that doesn't
        exist yet).
    """
    if "$" in root:
        _LOGGER.warning(
            "linux_bwrap: spec-supplied path %r contains '$' which is "
            "no longer expanded against the parent environment (security "
            "hardening — env-var expansion was a sandbox-widening lever "
            "when an attacker could shape the parent's env). Use literal "
            "paths or ~ instead.",
            root,
        )
    expanded = os.path.expanduser(root)
    path = Path(expanded)
    if not path.is_absolute():
        path = cwd / path
    return path.resolve(strict=False)


def _resolve_grant(cwd: Path, root: str) -> Path:
    """
    Resolve a read or write grant against *cwd* and reject a relative
    grant whose target leaves *cwd* through a symlink.

    Mask paths use :func:`_resolve_root` directly: a mask only denies
    access, so a symlink there must not block the launch.
    """
    resolved = _resolve_root(cwd, root)
    if _single_grant_resolution_enabled() and not _is_unchecked_grant(root):
        return Path(_contained_relative_grant(cwd, root, os.path.expanduser(root)))
    _check_relative_grant_containment(cwd, root)
    return resolved


def _single_grant_resolution_enabled() -> bool:
    """Return whether relative grants bind the containment-checked path.

    ``OMNIGENT_BWRAP_SINGLE_GRANT_RESOLUTION_ENABLED=0`` restores the earlier
    two-resolution behaviour as a kill switch.
    """
    return os.environ.get("OMNIGENT_BWRAP_SINGLE_GRANT_RESOLUTION_ENABLED", "").strip() != "0"


def _is_unchecked_grant(root: str) -> bool:
    """Return whether *root* is an absolute, ``~`` or ``..`` grant, which the
    containment check deliberately leaves to the spec author."""
    return Path(os.path.expanduser(root)).is_absolute() or ".." in Path(root).parts


def _is_same_path(a: Path, b: Path) -> bool:
    """
    Return whether two paths reference the same filesystem location
    after symlink-free resolution.

    :param a: First path to compare.
    :param b: Second path to compare.
    :returns: ``True`` when both paths resolve to the same string.
    """
    return a.resolve(strict=False) == b.resolve(strict=False)


def _ensure_executable_visible(argv: list[str], cwd: Path) -> list[str]:
    """
    Return any extra ``--ro-bind-try`` args needed so ``argv[0]`` (the
    helper interpreter) is reachable inside the sandbox.

    Bwrap exec's ``argv[0]`` literally — it does NOT follow symlinks on
    the host before exec — so every name in the path the kernel will
    traverse must be visible inside the sandbox. This walks the symlink
    chain at ``argv[0]`` hop-by-hop. At each hop, the literal path's
    parent and grandparent are bound at their literal names, with
    sources pointing at the fully-resolved real directories. That
    handles intermediate directory-symlinks: e.g. uv installs a
    version-floating symlink ``cpython-3.12 -> cpython-3.12.13``; the
    kernel traverses the literal ``cpython-3.12`` name, so we mount the
    real ``cpython-3.12.13`` contents there.

    Common cases:

    - ``/usr/bin/python3`` (literal == resolved): covered by
      ``--ro-bind-try /usr``; nothing extra emitted.
    - ``./.venv/bin/python`` inside cwd, symlinking into ``/usr``:
      covered by the cwd bind (literal) plus ``/usr`` (resolved);
      nothing extra emitted.
    - ``/home/me/omnigent/.venv/bin/python`` while the helper
      runs in ``/tmp/scratch`` (uv-managed Python with intermediate
      ``cpython-3.12`` symlink): binds the venv bin/lib roots at the
      literal paths and the uv-python install dir at its literal
      name, with the real ``cpython-3.12.13`` mounted there.
    - Pyenv-style ``$HOME/.pyenv/versions/3.12/bin/python``: same
      walk produces the binds needed whether or not the
      ``versions/3.12`` component is itself a symlink.

    :param argv: Helper argv. The function inspects ``argv[0]``.
    :param cwd: Effective working directory; used to skip binds for
        paths already covered by the cwd mount.
    :returns: Extra bwrap args (possibly empty) to insert before the
        cwd bind. Never includes a destination already covered by
        :data:`_DEFAULT_RO_DIRS` or by *cwd*.
    """
    return _interpreter_chain_binds(argv, [Path(p) for p in _DEFAULT_RO_DIRS] + [cwd])


def _interpreter_chain_binds(argv: Sequence[str], covered_prefixes: list[Path]) -> list[str]:
    """
    Walk ``argv[0]``'s symlink chain and return the ``--ro-bind-try``
    args needed to reach each hop, skipping destinations already
    covered by *covered_prefixes*.

    Factored out of :func:`_ensure_executable_visible` so the post-mask
    interpreter re-expose (:func:`_interpreter_reexpose_after_mask`) can
    reuse the exact same walk with a NARROWER covered set — the default
    mounts only, without cwd. cwd "covers" the interpreter only until
    the dotfile masker ``--tmpfs``-masks a hidden ancestor dir under it
    (e.g. a uv-tool install at ``~/.local/share/uv/tools/.../python``);
    re-running the walk against the default mounts alone yields the
    binds needed to punch the interpreter back through that mask.

    :param argv: Helper argv. Only ``argv[0]`` is inspected.
    :param covered_prefixes: Paths whose descendants need no explicit
        bind (already visible inside the sandbox).
    :returns: Extra bwrap args (possibly empty), as ``--ro-bind-try
        <src> <dst>`` triples.
    """
    if not argv:
        return []

    extra: list[str] = []
    seen_dest: set[Path] = set()

    def _emit(src: Path, dst: Path) -> None:
        if dst in seen_dest or dst == dst.parent or src == src.parent:
            return
        # The destination is the literal path bwrap/the kernel will
        # traverse. Skip when that literal lives under a default mount.
        if any(_is_within(dst, root, resolve=False) for root in covered_prefixes):
            return
        seen_dest.add(dst)
        extra.extend(["--ro-bind-try", str(src), str(dst)])

    def _emit_parent_pair(literal: Path) -> None:
        """Bind ``literal``'s parent and grandparent at their literal
        paths, sourcing from each path's realpath so intermediate
        directory-symlinks resolve correctly inside the sandbox."""
        if any(_is_within(literal, root, resolve=False) for root in covered_prefixes):
            return
        parent_literal = literal.parent
        parent_real = Path(os.path.realpath(str(parent_literal)))
        _emit(parent_real, parent_literal)
        gp_literal = parent_literal.parent
        if gp_literal != parent_literal:
            gp_real = Path(os.path.realpath(str(gp_literal)))
            _emit(gp_real, gp_literal)

    # Walk the symlink chain hop-by-hop until either a regular file is
    # reached or the visited-set catches a cycle. The 40-hop cap matches
    # Linux's MAXSYMLINKS / ELOOP threshold.
    visited: set[Path] = set()
    current = Path(os.path.abspath(str(Path(argv[0]))))
    for _ in range(40):
        if current in visited:
            break
        visited.add(current)
        _emit_parent_pair(current)
        try:
            if not current.is_symlink():
                break
            link = os.readlink(str(current))
        except OSError:
            break
        if link.startswith("/"):
            current = Path(link)
        else:
            current = Path(os.path.normpath(str(current.parent / link)))

    return extra


_BIND_FLAGS = frozenset(
    {"--bind", "--bind-try", "--ro-bind", "--ro-bind-try", "--dev-bind", "--dev-bind-try"}
)


def _default_readonly_bind_sources() -> tuple[str, ...]:
    """Share the persistent default mounts between launch and reuse validation."""
    return (*_DEFAULT_RO_DIRS, *_DEFAULT_ETC_FILES, *_DEFAULT_ETC_DIRS)


def _socket_mask_args(policy: SandboxPolicy) -> list[str]:
    """Return explicit socket masks shared by launch and fingerprint calculation."""
    return [
        arg
        for path in policy.deny_unix_socket_paths or []
        for arg in ("--bind-try", "/dev/null", str(path))
    ]


def _mount_target_identities(
    argv: Sequence[str], bound_roots: Sequence[str | Path]
) -> list[tuple[int, int, int | None] | None]:
    """Return mount identities and destination ancestors up to their bound root.

    Destinations are not followed (a mask covers the entry itself); bind
    sources are, since bwrap mounts what a symlinked source points at.
    """
    targets: list[tuple[str, bool]] = []
    for i, token in enumerate(argv[:-1]):
        if token == "--tmpfs":
            targets.append((argv[i + 1], False))
        elif token in _BIND_FLAGS and i + 2 < len(argv):
            targets += [(argv[i + 1], True), (argv[i + 2], False)]
    identities = [
        _path_identity(target, follow_symlinks=follow, track_file_changes=not follow)
        for target, follow in targets
    ]
    roots = {Path(root) for root in bound_roots}
    ancestors: dict[Path, None] = {}
    for target, follow in targets:
        path = Path(target)
        if follow or path in roots:
            continue
        for index, parent in enumerate(path.parents):
            if parent in roots:
                ancestors.update(dict.fromkeys(path.parents[: index + 1]))
                break
    # A symlink ancestor and its referent can each be replaced independently.
    identities.extend(
        _path_identity(parent, follow_symlinks=follow)
        for parent in ancestors
        for follow in (False, True)
    )
    return identities


def _path_identity(
    path: str | Path, *, follow_symlinks: bool, track_file_changes: bool = False
) -> tuple[int, int, int | None] | None:
    """Track entry identity and optional regular-file mask changes, or missing paths."""
    try:
        info = os.stat(path, follow_symlinks=follow_symlinks)
    except OSError:
        return None
    changed = info.st_ctime_ns if track_file_changes and stat.S_ISREG(info.st_mode) else None
    return info.st_dev, info.st_ino, changed


def _tmpfs_mask_dirs(mask_args: Sequence[str]) -> list[Path]:
    """
    Extract the directory destinations from dotfile-mask args.

    The masker emits directory masks as ``--tmpfs <dir>`` and
    file/symlink masks as ``--bind-try /dev/null <file>``. Only the
    ``--tmpfs`` dirs can be an ancestor that hides the interpreter, so
    those are what the re-expose pass needs to reason about.

    :param mask_args: The bwrap args produced by
        :func:`_dotfile_and_symlink_mask_args`.
    :returns: The ``--tmpfs`` destination paths, in emit order.
    """
    dirs: list[Path] = []
    i = 0
    while i < len(mask_args):
        token = mask_args[i]
        if token == "--tmpfs" and i + 1 < len(mask_args):
            dirs.append(Path(mask_args[i + 1]))
            i += 2
        elif token == "--bind-try":
            i += 3
        else:
            i += 1
    return dirs


def _interpreter_reexpose_after_mask(
    argv: Sequence[str], masked_dirs: Sequence[Path]
) -> list[str]:
    """
    Re-expose the helper interpreter chain ON TOP of dotfile masks.

    :func:`_ensure_executable_visible` skips explicit binds for an
    interpreter that cwd nominally covers. When cwd is an ancestor of
    the interpreter and the interpreter lives under a hidden dir (e.g. a
    ``uv tool``-installed omnigent at
    ``~/.local/share/uv/tools/omnigent/bin/python``), the dotfile masker
    ``--tmpfs``-masks that dir — and, being emitted last, the mask wins
    over the cwd bind, so the interpreter vanishes and bwrap's
    ``execvp`` fails with ``ENOENT``.

    This recomputes the interpreter binds WITHOUT the cwd-coverage skip
    (only the always-present default mounts count as covered) and keeps
    only the ones that land STRICTLY inside a masked dir. Emitted after
    the mask, they layer over it and reach exactly the interpreter
    subtree — never the masked dir itself (which would re-expose the
    whole ``.local`` and defeat the mask) and never paths the mask never
    touched (which would be redundant with the cwd bind).

    :param argv: Helper argv; only ``argv[0]`` is inspected.
    :param masked_dirs: Directory paths the dotfile masker ``--tmpfs``-ed
        (from :func:`_tmpfs_mask_dirs`).
    :returns: Extra ``--ro-bind-try`` triples, or empty when nothing the
        interpreter needs was masked.
    """
    if not argv or not masked_dirs:
        return []
    binds = _interpreter_chain_binds(argv, [Path(p) for p in _DEFAULT_RO_DIRS])
    out: list[str] = []
    for i in range(0, len(binds) - 2, 3):
        flag, src, dst = binds[i], binds[i + 1], binds[i + 2]
        dst_path = Path(dst)
        # Strictly inside a masked dir: within it, but not the dir
        # itself (equal would re-expose the whole masked dotdir).
        if any(
            _is_within(dst_path, m, resolve=False) and not _is_within(m, dst_path, resolve=False)
            for m in masked_dirs
        ):
            out.extend([flag, src, dst])
    return out


def _is_within(path: Path, root: Path, *, resolve: bool = True) -> bool:
    """
    Return whether *path* is *root* or a descendant of *root*.

    By default both paths are passed through ``resolve(strict=False)``
    before comparison, so symlinks under cwd that point into safe
    roots (e.g. ``./.venv/bin/python`` → ``/usr/bin/python3.12``)
    count as "within" the safe root for safety checks.

    Set *resolve* to ``False`` for path-string-prefix checks where
    symlink dereferencing would mask the literal path's location —
    e.g. when verifying that ``argv[0]`` (the literal exec path that
    bwrap will pass to ``execvp``) is reachable inside the sandbox.

    :param path: Candidate path, e.g. ``/usr/bin/python3``.
    :param root: Prefix path, e.g. ``/usr``.
    :param resolve: Whether to resolve symlinks before comparison.
    :returns: ``True`` when *path* equals or lives under *root* under
        the chosen resolution mode.
    """
    if resolve:
        compare_path = path.resolve(strict=False)
        compare_root = root.resolve(strict=False)
    else:
        # Use absolute() to normalise '..' / cwd-relative components
        # without following symlinks. Drop trailing slashes by
        # normalising both sides through pathlib.
        compare_path = Path(os.path.abspath(str(path)))
        compare_root = Path(os.path.abspath(str(root)))
    try:
        compare_path.relative_to(compare_root)
        return True
    except ValueError:
        return False


def _bwrap_safe_roots(
    cwd: Path, policy: SandboxPolicy, argv: Sequence[str] | None = None
) -> list[Path]:
    """
    Build the "already exposed" path set used by the cwd walker to
    decide which symlinks are escaping.

    Includes the bwrap-specific default mounts (``/usr``, ``/lib*``,
    ``/bin``, ``/sbin``, ``/proc``, ``/dev``, ``/tmp``), the cwd, the
    policy's read/write roots, AND — when *argv* is supplied — the
    literal-and-resolved parent (and grandparent) of ``argv[0]`` so
    the dotfile walker doesn't mask the helper interpreter symlink.

    Without the interpreter widening, a ``read_paths`` grant covering
    a workspace whose venv resolves into a non-default install root
    (e.g. ``/opt/hostedtoolcache/Python/.../bin/python3.12`` on
    GitHub-hosted Linux runners, where ``/opt`` is NOT in
    :data:`_DEFAULT_RO_DIRS`) would have the S5 read_paths scan flag
    ``.venv/bin/python`` as an escaping symlink and emit a
    ``--bind /dev/null`` mask over it — making the helper unspawnable
    with the bwrap error
    ``Can't create file at .venv/bin/python: No such file or directory``.
    Including the resolved interpreter parents keeps the scanner
    consistent with what :func:`_ensure_executable_visible` will
    already bind in for the helper.

    Backends that expose a different default mount set (e.g.
    ``darwin_seatbelt``) build their own list with the same shape.

    :param cwd: Resolved cwd path.
    :param policy: Sandbox policy whose read/write roots also count
        as safe.
    :param argv: Optional helper argv; when present, ``argv[0]``'s
        literal-and-resolved parent / grandparent are added so the
        walker doesn't mask the interpreter symlink.
    :returns: List of safe root paths.
    """
    safe_roots: list[Path] = [cwd]
    safe_roots.extend(Path(p) for p in _DEFAULT_RO_DIRS)
    safe_roots.append(Path("/proc"))
    safe_roots.append(Path("/dev"))
    safe_roots.append(Path("/tmp"))
    if policy.read_roots is not None:
        safe_roots.extend(policy.read_roots)
    safe_roots.extend(policy.write_roots)
    if argv:
        safe_roots.extend(_interpreter_safe_roots(argv))
    return safe_roots


def _interpreter_safe_roots(argv: Sequence[str]) -> list[Path]:
    """
    Compute the safe-root widening that mirrors
    :func:`_ensure_executable_visible`.

    Returns the literal-and-resolved parent and grandparent of
    ``argv[0]`` so the dotfile walker treats the helper interpreter
    (and the typical venv ``bin/`` + ``lib/`` siblings) as
    already-exposed, regardless of whether the resolved Python sits
    under a non-default mount root like ``/opt/hostedtoolcache`` on
    GitHub Actions Linux runners.

    :param argv: Helper argv. Only ``argv[0]`` is inspected.
    :returns: List of safe root paths derived from the interpreter
        location. Empty when *argv* is empty.
    """
    if not argv:
        return []
    exe_literal = Path(argv[0])
    exe_resolved = exe_literal.resolve(strict=False)
    candidates: set[Path] = set()
    for exe in (exe_literal, exe_resolved):
        parent = exe.parent
        if str(parent) not in {"", "/"}:
            candidates.add(parent)
        grandparent = parent.parent
        if str(grandparent) not in {"", "/"}:
            candidates.add(grandparent)
    return sorted(candidates, key=str)


def _dotfile_and_symlink_mask_args(
    cwd: Path,
    allow_hidden: list[str],
    policy: SandboxPolicy,
    argv: Sequence[str] | None = None,
) -> list[str]:
    """
    Build the bwrap mount args needed to mask dotfile / escaping
    entries the helper must not see, across cwd and every spec-supplied
    ``read_paths`` / ``write_paths`` root.

    Thin emitter over :func:`omnigent.inner._cwd_scan.scan_cwd_mask_entries`:
    the shared walker decides *which* paths to mask (dotfiles by
    basename + escaping symlinks); this function maps each
    :class:`MaskedEntry` to the bwrap mount triple that hides it.

    Mask shape depends on entry kind because bwrap mount targets are
    type-checked at the kernel level:

    - **Directories** are masked with ``--tmpfs <path>`` — the agent
      sees an empty in-memory directory.
    - **Files / symlinks / sockets** are masked with
      ``--bind-try /dev/null <path>`` — the agent sees what looks like
      an empty file (reads return EOF, writes are discarded).
      ``/dev/null`` is always present inside the sandbox via the
      ``--dev /dev`` mount. ``--bind-try`` (rather than ``--bind``)
      tolerates TOCTOU races: transient files (e.g. ``.coverage.*``)
      may vanish between the scan and the ``bwrap`` exec; the
      ``-try`` variant silently skips the mount instead of aborting.

    S5 (security): the walk covers each ``read_paths`` AND
    ``write_paths`` root in addition to ``cwd`` so a broad grant like
    ``read_paths: ["~/"]`` — or a ``write_paths`` dir outside cwd — does
    NOT leave ``~/.aws``, ``~/.ssh``, ``~/.config/gcloud`` etc. readable
    (or writable) just because the dotfile masker used to be cwd-only.
    :func:`omnigent.inner._cwd_scan.merge_scan_roots` folds both grant
    lists into one deduplicated set: roots under ``cwd`` are dropped (the
    cwd pass covered them) and a root nested under another kept root is
    walked once. Per-path dedup runs across all passes.

    See :mod:`omnigent.inner._cwd_scan` for the masking-decision
    semantics, walk-cap behaviour, and the
    ``cwd_hidden_scan_max_entries`` / ``cwd_hidden_scan_overflow``
    tuning knobs. Each root is walked under the same cap; a
    ``read_paths: ["~/"]`` grant will almost always trip it and the
    resulting :class:`OSError` points at the same tunables (the
    right answer in almost every case is to narrow the grant).

    :param cwd: Effective working directory of the helper, already
        resolved (no symlinks).
    :param allow_hidden: Dotfile / dotdir basenames that pass through
        unmasked at any depth, e.g. ``[".venv"]``.
    :param policy: Sandbox policy. Provides the read/write roots that
        contribute to the symlink-escape safe set and the
        ``cwd_hidden_scan_max_entries`` / ``cwd_hidden_scan_overflow``
        knobs.
    :returns: Flat list of bwrap argv tokens (alternating
        ``--tmpfs <path>`` and ``--bind-try /dev/null <path>`` triples).
        Empty when nothing worth masking was found.
    :raises OSError: When the entry cap is reached and the policy's
        overflow mode is ``"error"``.
    """
    safe_roots = _bwrap_safe_roots(cwd, policy, argv=argv)
    seen_mask_paths: set[str] = set()
    entries = scan_cwd_mask_entries(
        cwd,
        allow_hidden=allow_hidden,
        safe_roots=safe_roots,
        max_entries=policy.cwd_hidden_scan_max_entries,
        overflow=policy.cwd_hidden_scan_overflow,
        recursive=policy.cwd_hidden_scan_recursive,
        logger_name=__name__,
    )
    for entry in entries:
        seen_mask_paths.add(str(entry.path))
    # Extend the mask to every read_paths AND write_paths root that the
    # cwd scan didn't already cover. ``merge_scan_roots`` folds both
    # grant lists into one deduplicated, ancestor-first set (dropping
    # roots under cwd and roots nested under another kept root) so an
    # overlapping or doubly-granted path is walked once, not per-lever.
    for root in merge_scan_roots(
        cwd,
        policy.read_roots,
        policy.write_roots,
        recursive=policy.cwd_hidden_scan_recursive,
        skip_roots=policy.mask_scan_skip_roots,
    ):
        try:
            extra = scan_cwd_mask_entries(
                root,
                allow_hidden=allow_hidden,
                safe_roots=safe_roots,
                max_entries=policy.cwd_hidden_scan_max_entries,
                overflow=policy.cwd_hidden_scan_overflow,
                recursive=policy.cwd_hidden_scan_recursive,
                logger_name=__name__,
                scope_label="read_paths/write_paths",
            )
        except OSError as err:
            # Re-raise with grant-specific advice, forwarding the
            # walker's own message verbatim — it already names the
            # overflowed root (passed as the walk's scope) and the
            # unfinished directories, so we don't want to drop that
            # detail by rewriting the text from scratch.
            raise OSError(
                f"dotfile mask scan overflowed while walking read_paths/write_paths "
                f"root {root}. Narrow the grant or tune the scan limits. {err}"
            ) from err
        for entry in extra:
            key = str(entry.path)
            if key in seen_mask_paths:
                continue
            seen_mask_paths.add(key)
            entries.append(entry)
    # Explicit operator-declared masks: hide these regardless of name
    # or depth, on top of the dotfile walk. Kind is decided by a stat
    # so a directory tmpfs-masks and a file /dev/null-masks; a missing
    # path is dropped by the re-stat below. ``is_dir`` follows symlinks
    # (unlike the walker's ``follow_symlinks=False``), so a symlink to a
    # directory tmpfs-masks at the link location.
    for mask_path in policy.mask_paths or []:
        key = str(mask_path)
        if key in seen_mask_paths:
            continue
        seen_mask_paths.add(key)
        kind: MaskKind = "dir" if mask_path.is_dir() else "file"
        entries.append(MaskedEntry(path=mask_path, kind=kind))
    args: list[str] = []
    for entry in entries:
        # Re-stat just before emitting: a mask overlays onto an EXISTING
        # path, so a transient dotfile (e.g. coverage.py's `.coverage.*`)
        # that vanished since the scan would force bwrap to create the
        # mountpoint inside the ro-bound cwd and abort. Skipping a gone
        # target is safe — persistent host dotfiles still exist and are
        # still masked.
        if not _path_exists_lstat(entry.path):
            continue
        # Symlinks are skipped: bwrap resolves a mount destination through
        # the final symlink, so both mask shapes abort the whole namespace
        # ("Can't create file at <link>" / "Can't mount tmpfs on <link>")
        # and kill the launcher at spawn. Skipping is safe because the mount
        # namespace already confines symlink resolution — the link is
        # followed inside the sandbox view, where an escaping target is
        # either unmounted or independently masked.
        if entry.path.is_symlink():
            continue
        if entry.kind == "dir":
            args.extend(["--tmpfs", str(entry.path)])
        else:
            args.extend(["--bind-try", "/dev/null", str(entry.path)])
    return args


def _path_exists_lstat(path: Path) -> bool:
    """
    Return whether *path* exists without following a final symlink.

    ``lstat`` (not ``stat``) so a dangling / escaping symlink still
    counts as present and gets masked.

    :param path: Candidate mask target.
    :returns: ``True`` when the path still exists (including broken
        symlinks), ``False`` when it has been removed.
    """
    try:
        os.lstat(path)
    except OSError:
        return False
    return True


def _scratch_tmpdir(write_roots: list[Path]) -> Path | None:
    """
    Return the first ``write_root`` that lives under the system tempdir.

    :func:`omnigent.inner.sandbox.create_private_tmpdir` returns a
    path under ``tempfile.gettempdir()`` (typically ``/tmp/...``).
    The helper-spawn site adds it to ``write_roots`` via
    :func:`omnigent.inner.sandbox.with_additional_write_roots`, so
    we identify it here by checking which ``write_root`` is under
    the system tempdir prefix. Used to set ``$TMPDIR`` etc. inside
    the sandbox.

    :param write_roots: The policy's resolved write roots, including
        any paths added by the spawn-site augmentation.
    :returns: The scratch tmpdir path, or ``None`` when the helper
        wasn't given one (e.g. tests that build a policy by hand).
    """
    import tempfile

    sys_tmp = Path(tempfile.gettempdir()).resolve(strict=False)
    for root in write_roots:
        try:
            if _is_within(root, sys_tmp):
                return root
        except OSError:
            continue
    return None


register_backend(BwrapSandboxBackend())
