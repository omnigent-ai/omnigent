"""Central, dependency-light platform flags and OS-portability helpers.

omnigent grew up on Linux/macOS and bakes a number of POSIX assumptions into
process management, shells, and user identity. This module is the single place
that answers "which OS are we on?" and provides the small portable primitives
that the rest of the package uses instead of branching on :data:`os.name`
ad hoc.

Keep this module import-cheap and free of heavy/optional dependencies: it is
imported very early (and on Windows it must import before any POSIX-only module
would otherwise crash), so it must never pull in ``fcntl``/``termios``/``pty``
or anything platform-specific at module top level.
"""

from __future__ import annotations

import getpass
import hashlib
import logging
import os
import platform
import shutil
import sys
from collections.abc import Callable
from contextlib import suppress
from pathlib import Path

_logger = logging.getLogger(__name__)


# Common global install dirs for npm/homebrew CLIs, probed when a binary isn't
# on ``PATH``. The host daemon snapshots ``PATH`` at spawn and never refreshes
# it, so a CLI installed into an nvm/npm/homebrew bin dir that only interactive
# shell init puts on ``PATH`` is invisible to ``shutil.which``.
def _cli_fallback_dirs() -> tuple[Path, ...]:
    """Return the global install dirs to probe when a CLI isn't on ``PATH``.

    Includes nvm's version-specific bin dirs (``~/.nvm/versions/node/*/bin``),
    where npm global installs land under nvm — the common driver of a CLI that
    a foreground shell sees but the daemon's frozen ``PATH`` doesn't. Windows
    probes only the home-based dirs: ``/usr/local/bin`` there is a drive-root
    path (``C:\\usr\\local\\bin``) that any local user can create.
    """
    home = Path.home()
    dirs = [home / ".local" / "bin"]
    if not IS_WINDOWS:
        dirs += [Path("/usr/local/bin"), Path("/opt/homebrew/bin")]
    dirs.append(home / ".npm-global" / "bin")
    # nvm keeps global bins per Node version; newest first so a current install
    # wins over a stale one. Sort by parsed numeric version (so v10 > v9, not
    # the lexicographic order in which "v10" < "v9").
    nvm_versions = home / ".nvm" / "versions" / "node"
    with suppress(OSError):
        version_dirs = [p for p in nvm_versions.iterdir() if p.is_dir()]
        version_dirs.sort(key=lambda p: _parse_node_version(p.name), reverse=True)
        dirs.extend(p / "bin" for p in version_dirs)
    return tuple(dirs)


def _parse_node_version(name: str) -> tuple[int, ...]:
    """Parse an nvm version dir name (e.g. ``"v20.5.0"``) into a sortable tuple.

    Non-numeric or malformed names sort lowest (empty tuple) so real versions
    win over anything unparseable.
    """
    parts = name.lstrip("v").split(".")
    try:
        return tuple(int(p) for p in parts)
    except ValueError:
        return ()


#: Extensions probed when ``PATHEXT`` is unset or empty: the CLI shim types
#: from ``shutil.which``'s Windows default, without its script types
#: (``.VBS;.JS;.WS;.MSC``).
_WINDOWS_DEFAULT_PATHEXT = ".COM;.EXE;.BAT;.CMD"


def _fallback_candidate_names(name: str) -> list[str]:
    """Return the basenames to probe for *name* in each fallback dir.

    Mirrors :func:`shutil.which` with ``X_OK`` on Windows: the ``PATHEXT``
    spellings, preceded by the name itself only when it already carries a
    ``PATHEXT`` suffix. An extensionless file such as npm's ``codex`` sh shim
    is never returned. POSIX probes the bare name only.
    """
    if not IS_WINDOWS:
        return [name]
    # PATHEXT is ``;``-delimited on Windows; ``or`` also covers an empty value.
    pathext = os.environ.get("PATHEXT") or _WINDOWS_DEFAULT_PATHEXT
    # Like ``shutil.which``, drop trailing dots (``.EXE.``); a lone ``.`` is
    # dropped too, so it can't make extensionless shims match.
    extensions = [ext.rstrip(".") for ext in pathext.split(";") if ext.rstrip(".")]
    names = [name + ext for ext in extensions]
    if any(name.upper().endswith(ext.upper()) for ext in extensions):
        names.insert(0, name)
    return names


def cli_binaries_on_path(name: str) -> list[str]:
    """Return every executable called *name* on ``PATH``, in search order."""
    found: list[str] = []
    for directory in os.environ.get("PATH", "").split(os.pathsep):
        if not directory:
            continue
        for candidate_name in _fallback_candidate_names(name):
            candidate = os.path.join(directory, candidate_name)
            if (
                candidate not in found
                and os.path.isfile(candidate)
                and os.access(candidate, os.X_OK)
            ):
                found.append(candidate)
    return found


def resolve_cli_binary(
    name: str,
    *,
    env_var: str | None = None,
    which: Callable[[str], str | None] | None = None,
) -> str | None:
    """Resolve a CLI binary that may live off the process ``PATH``.

    Checks an optional ``env_var`` override first (an explicit path or a name
    on ``PATH``), then ``PATH`` via :func:`shutil.which`, then a ladder of
    common global install dirs (:func:`_cli_fallback_dirs`). This survives the
    host daemon's frozen ``PATH``, which omits nvm/npm/homebrew bin dirs that
    only interactive shell init adds. On Windows the ladder probes the
    ``PATHEXT`` spellings (``claude.exe``, ``codex.cmd``) in the order
    :func:`shutil.which` uses. Returns ``None`` when none resolve; the
    caller decides whether that's fatal.

    :param name: The binary name, e.g. ``"codex"`` or ``"claude"``.
    :param env_var: Optional env var holding an override path/name, e.g.
        ``"OMNIGENT_CODEX_PATH"``.
    :param which: PATH-lookup hook, defaulting to :func:`shutil.which`. The
        native harness resolvers thread their own test seam through here; the
        fallback ladder always uses the real filesystem.
    :returns: An absolute path to the executable, or ``None``.
    """
    which = shutil.which if which is None else which
    if env_var:
        override = os.environ.get(env_var, "").strip()
        if override:
            resolved = which(override)
            if resolved:
                return resolved
            if os.access(override, os.X_OK) and os.path.isfile(override):
                return override
            # A set-but-unresolvable override (typo, moved/non-executable
            # binary) silently falling through to PATH would launch a
            # *different* binary than intended — warn so the misconfig surfaces.
            _logger.warning(
                "%s=%r does not resolve to an executable file; falling back to PATH for %r.",
                env_var,
                override,
                name,
            )
    on_path = which(name)
    if on_path is not None:
        return on_path
    candidates = _fallback_candidate_names(name)
    for directory in _cli_fallback_dirs():
        for candidate_name in candidates:
            candidate = directory / candidate_name
            # os.path.isfile reads an unsearchable dir as absent; Path.is_file raises.
            if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
                return str(candidate)
    return None


#: True on native Windows (cmd/PowerShell), i.e. ``os.name == "nt"``. This is
#: *not* true under WSL, where Python reports a Linux platform.
IS_WINDOWS = os.name == "nt"
#: True on any POSIX host (Linux, macOS, BSD, WSL).
IS_POSIX = os.name == "posix"
#: True on Linux specifically (the only platform with bwrap + seccomp).
IS_LINUX = sys.platform.startswith("linux")
#: True on macOS specifically (the seatbelt sandbox platform).
IS_DARWIN = sys.platform == "darwin"


def is_wsl() -> bool:
    """Return whether this Linux process is running under Windows Subsystem for Linux.

    WSL reports itself as Linux to Python, so this deliberately checks the
    kernel identity rather than relying on :data:`sys.platform`.
    """
    if not IS_LINUX:
        return False
    try:
        version = Path("/proc/version").read_text(encoding="utf-8")
    except OSError:
        version = ""
    kernel_identity = " ".join(
        (version, platform.release(), platform.version(), platform.uname().release)
    ).lower()
    return "microsoft" in kernel_identity or "wsl" in kernel_identity


#: Non-sensitive Windows environment variables that a spawned omnigent
#: subprocess needs to function, for env-passthrough allowlists that otherwise
#: assume POSIX names. Python uppercases env keys on Windows, so these match
#: ``os.environ`` as stored; they are absent on POSIX, so including them in an
#: allowlist is a no-op there (only present vars pass through).
#:
#: - ``SYSTEMROOT`` is MANDATORY: Winsock loads its providers from
#:   ``%SystemRoot%\system32\mswsock.dll``, so a child without it dies at
#:   ``import asyncio`` with ``WinError 10106`` (WSAEPROVIDERFAILEDINIT).
#: - ``USERPROFILE`` / ``HOMEDRIVE`` / ``HOMEPATH`` let ``Path.home()`` /
#:   ``expanduser("~")`` resolve (the Windows analog of POSIX ``HOME``).
#: - ``APPDATA`` / ``LOCALAPPDATA`` are where Windows apps (keyring, pip, npm,
#:   …) keep per-user config and cache.
#: - ``PROGRAMDATA``: Win32-OpenSSH reads ``%ProgramData%\ssh``; without it ssh,
#:   ssh-keygen and ssh-add exit 255 silently, breaking git over SSH.
#: - The rest let a Windows process and shell resolve binaries normally.
#:
#: All are path/identity constants, not credentials — consistent with POSIX
#: ``HOME``/``PATH`` already being allowed.
WINDOWS_ENV_PASSTHROUGH: tuple[str, ...] = (
    "SYSTEMROOT",
    "SYSTEMDRIVE",
    "WINDIR",
    "COMSPEC",
    "PATHEXT",
    "NUMBER_OF_PROCESSORS",
    "PROCESSOR_ARCHITECTURE",
    "PROCESSOR_IDENTIFIER",
    "PROCESSOR_LEVEL",
    "PROCESSOR_REVISION",
    "USERPROFILE",
    "HOMEDRIVE",
    "HOMEPATH",
    "APPDATA",
    "LOCALAPPDATA",
    "PROGRAMDATA",
)


def default_shell_argv(command: str) -> list[str]:
    """
    Build the argv to run ``command`` through the host's default shell.

    On POSIX this mirrors the long-standing behavior: prefer ``bash`` with
    ``--noprofile --norc`` (skip user rc files for a predictable environment),
    falling back to ``sh -c``. On Windows there is no ``/bin/sh``; route through
    ``cmd.exe`` (``%COMSPEC%``) with ``/c``.

    :param command: The shell command string to execute.
    :returns: An argv list suitable for :func:`subprocess.Popen` (no
        ``shell=True`` needed).
    """
    if IS_WINDOWS:
        comspec = os.environ.get("COMSPEC", "cmd.exe")
        return [comspec, "/c", command]
    import shutil

    bash = shutil.which("bash")
    if bash:
        return [bash, "--noprofile", "--norc", "-c", command]
    sh = shutil.which("sh") or "/bin/sh"
    return [sh, "-c", command]


#: Interactive shells we honor from ``$SHELL`` for a user terminal. Anything
#: outside this set (or a ``$SHELL`` that doesn't resolve on PATH) falls back to
#: bash for a predictable pane.
_KNOWN_INTERACTIVE_SHELLS = frozenset({"bash", "zsh", "fish", "sh", "dash", "ksh", "tcsh"})

#: Mainstream interactive shells we proactively offer as launch choices (the
#: "New shell" picker), in display order. The user's ``$SHELL`` is always
#: offered first regardless (see :func:`installed_interactive_shells`); this is
#: the set of well-known alternatives we surface beyond it.
_OFFERED_INTERACTIVE_SHELLS = ("bash", "zsh", "fish")


def normalize_interactive_shells(shells: object) -> list[str]:
    """Return supported shell basenames in input order, without duplicates."""
    if not isinstance(shells, (list, tuple)):
        return []
    normalized: list[str] = []
    for shell in shells:
        if (
            isinstance(shell, str)
            and shell in _KNOWN_INTERACTIVE_SHELLS
            and shell not in normalized
        ):
            normalized.append(shell)
    return normalized


#: Standard absolute locations for interactive shells, probed when a shell
#: isn't on ``PATH``. The host daemon snapshots ``PATH`` at spawn; a daemon
#: launched from a GUI / ``launchd`` / minimal-env context inherits a stripped
#: ``PATH`` that omits ``/bin`` (or ``/usr/bin``), where the system shells live
#: — so a bare ``shutil.which("zsh")`` misses them there even though they exist.
_INTERACTIVE_SHELL_DIRS = ("/bin", "/usr/bin", "/usr/local/bin", "/opt/homebrew/bin")


def _resolve_interactive_shell(name: str) -> str | None:
    """Resolve an interactive-shell basename to an executable, off ``PATH`` too.

    Accepts known basenames only. A matching executable absolute ``$SHELL``
    wins, followed by ``PATH`` and the well-known absolute shell dirs
    (:data:`_INTERACTIVE_SHELL_DIRS`). This survives the host
    daemon's frozen/stripped ``PATH`` — the driver of the "only bash offered"
    bug on GUI/launchd-launched hosts — where the shells exist on disk but not
    on the daemon's ``PATH``.

    :param name: A shell basename such as ``"zsh"`` or ``"bash"``.
    :returns: An executable path, or ``None`` when the shell isn't installed.
    """
    import shutil

    if name not in _KNOWN_INTERACTIVE_SHELLS or os.path.basename(name) != name:
        return None

    login_shell = os.environ.get("SHELL", "").strip()
    if (
        os.path.isabs(login_shell)
        and os.path.basename(login_shell) == name
        and os.path.isfile(login_shell)
        and os.access(login_shell, os.X_OK)
    ):
        return login_shell

    on_path = shutil.which(name)
    if on_path is not None:
        return on_path
    for directory in _INTERACTIVE_SHELL_DIRS:
        candidate = os.path.join(directory, name)
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    return None


def default_interactive_shell() -> str:
    """
    Basename of the user's login shell for an interactive terminal.

    Reads ``$SHELL`` and keeps its basename when it names a known shell that
    resolves — trusting ``$SHELL``'s own absolute path, then ``PATH``, then the
    standard shell dirs (:func:`_resolve_interactive_shell`); otherwise falls
    back to ``"bash"``. Returns a basename for the host inventory; the runner
    on that host resolves the launch path and honors the same ``$SHELL``.

    :returns: A shell basename such as ``"zsh"``, ``"fish"``, or ``"bash"``.
    """
    if IS_WINDOWS:
        # Native tmux/PTY terminals are unsupported on Windows anyway.
        return "bash"

    shell = os.environ.get("SHELL", "").strip()
    name = os.path.basename(shell)
    if name in _KNOWN_INTERACTIVE_SHELLS:
        # ``$SHELL`` is already an absolute executable path — trust it directly
        # rather than re-resolving its basename against a ``PATH`` that may be
        # stripped, so the login shell is honored even on a frozen-PATH daemon.
        if os.path.isabs(shell) and os.path.isfile(shell) and os.access(shell, os.X_OK):
            return name
        if _resolve_interactive_shell(name):
            return name
    return "bash"


def installed_interactive_shells() -> list[str]:
    """
    Ordered, deduped shell basenames to offer for a new interactive terminal.

    The user's login shell (:func:`default_interactive_shell`) comes first — so
    the "New shell" affordance can treat entry ``[0]`` as the click default —
    followed by any mainstream alternatives (bash/zsh/fish) that resolve
    (:func:`_resolve_interactive_shell`, which also probes standard shell dirs
    off ``PATH``). Always non-empty (the default is always present, and bash is
    the ultimate fallback).

    :returns: Basenames such as ``["zsh", "bash", "fish"]`` — the default first.
    """
    ordered = [default_interactive_shell()]
    if IS_WINDOWS:
        # Native tmux/PTY terminals are unsupported on Windows anyway; the lone
        # bash default from above is all we can meaningfully offer.
        return ordered

    for name in _OFFERED_INTERACTIVE_SHELLS:
        if name not in ordered and _resolve_interactive_shell(name):
            ordered.append(name)
    return ordered


def stable_user_id() -> str:
    """
    A stable, filesystem-safe token identifying the current OS user.

    Used to namespace per-user scratch directories (e.g.
    ``omnigent-<id>`` / ``claude-<id>`` under the temp dir). On POSIX this is
    the numeric uid, matching historical behavior. Windows has no ``getuid``;
    derive a short hex digest from the login name so the value is stable across
    runs and safe to embed in a path.

    The digest is for path namespacing only — not security — so ``getuser``'s
    value never needs to be recoverable or collision-proof against an
    adversary; it just needs to be stable and filesystem-safe. SHA-256 with
    ``usedforsecurity=False`` documents that intent (and avoids flagging SHA-1).

    :returns: A short string with no path separators or shell-special chars.
    """
    if IS_POSIX and hasattr(os, "getuid"):
        return str(os.getuid())
    try:
        name = getpass.getuser()
    except (OSError, KeyError, ModuleNotFoundError):
        name = os.environ.get("USERNAME") or os.environ.get("USER") or "user"
    return hashlib.sha256(name.encode("utf-8"), usedforsecurity=False).hexdigest()[:12]


def resolve_repo_symlink(path: Path) -> Path:
    """
    Follow a Git symlink that a no-symlink Windows checkout left as a text file.

    On Windows with ``core.symlinks=false`` (the default when Developer Mode is
    off and Git was not run elevated), Git materializes a repository symlink as a
    *regular file* whose entire content is the link target — e.g. the checked-out
    ``omnigent/resources/examples/polly`` is a 23-byte file containing
    ``../../../examples/polly`` rather than a link to that directory. Code that
    expects to open the linked directory then reads this stub instead (the
    symptom: ``expected YAML mapping at top level, got str``).

    Detect that exact shape — a small, single-line regular file whose content,
    resolved relative to the stub's parent, names an existing path — and return
    the real target. Everything else (real directories, real symlinks, genuine
    single-file specs, multi-line or unresolvable content) is returned
    unchanged. No-op off Windows, where the symlink is followed natively.

    :param path: The path as resolved from packaged resources.
    :returns: The dereferenced target on Windows when *path* is a Git-symlink
        stub, otherwise *path* unchanged.
    """
    if not IS_WINDOWS:
        return path
    try:
        if not path.is_file() or path.stat().st_size > 4096:
            return path
        body = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return path
    target = body.strip()
    if not target or "\n" in target:
        return path
    candidate = path.parent / target
    if candidate.exists():
        return candidate.resolve()
    return path
