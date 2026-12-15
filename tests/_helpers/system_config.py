"""Run a runner whose Claude Code and Codex see test-owned system config, not the machine's."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Iterator, Mapping
from contextlib import AbstractContextManager, contextmanager
from pathlib import Path

#: The ``/etc`` directories Claude Code (managed settings) and Codex (system,
#: managed and requirements layers) read on Linux.
SYSTEM_CONFIG_DIRS = ("claude-code", "codex")

# Runs before Omnigent is imported, while the interpreter is still single-threaded,
# which a new user namespace requires.
_BOOTSTRAP = """
import ctypes, os, runpy, sys
uid, gid = os.getuid(), os.getgid()
os.unshare(os.CLONE_NEWUSER | os.CLONE_NEWNS)
for name, text in (("setgroups", "deny"), ("uid_map", f"{{uid}} {{uid}} 1"),
                   ("gid_map", f"{{gid}} {{gid}} 1")):
    with open(f"/proc/self/{{name}}", "w") as handle:
        handle.write(text)
libc = ctypes.CDLL(None, use_errno=True)
for source, target, kind, flags, data in (
    (b"none", b"/", None, 16384 | 262144, None),
    (b"overlay", b"/etc", b"overlay", 0, {options!r}),
):
    if libc.mount(source, target, kind, flags, data) != 0:
        raise OSError(ctypes.get_errno(), f"cannot mount {{target!r}} for test system config")
{run}
"""
_RUN_RUNNER = """sys.argv = ["omnigent.runner._entry"]
runpy.run_module("omnigent.runner._entry", run_name="__main__", alter_sys=True)"""


def system_config_isolation_unavailable() -> str | None:
    """
    Why this host cannot run :func:`system_config_runner_bootstrap`, if it cannot.

    It needs Linux, unprivileged user namespaces, ``user.*`` xattrs where the overlay's
    upper layer lives and an overlay mounted with ``userxattr``.

    :returns: The reason, e.g. ``"[Errno 1] Operation not permitted"``, or ``None``.
    """
    if sys.platform != "linux":
        return "requires Linux"
    try:
        with _bootstrap({}, "pass") as code:
            probe = subprocess.run(
                [sys.executable, "-c", code], capture_output=True, text=True, timeout=30
            )
    except (OSError, subprocess.TimeoutExpired) as error:
        return str(error)
    if probe.returncode != 0:
        return probe.stderr.strip().splitlines()[-1] if probe.stderr.strip() else "probe failed"
    return None


def system_config_runner_bootstrap(files: Mapping[str, str]) -> AbstractContextManager[str]:
    """
    Yield ``ServerRunner.start_runner(bootstrap=...)`` code over test-owned system config.

    The runner and every process it starts, such as tmux, Claude Code and Codex, run in
    a private user and mount namespace whose ``/etc`` overlays the machine's. There
    each of :data:`SYSTEM_CONFIG_DIRS` holds only the caller's files, so a machine's
    own managed settings neither leak into nor hide the scenario. Linux only.

    :param files: Contents by path under ``/etc``, e.g.
        ``{"claude-code/managed-settings.json": '{"permissions": {}}'}``.
    :returns: A context whose value is Python source for ``python -c``.
    """
    return _bootstrap(files, _RUN_RUNNER)


@contextmanager
def _bootstrap(files: Mapping[str, str], run: str) -> Iterator[str]:
    # An overlay's upper layer cannot live on overlayfs, which /tmp can be.
    parent = "/dev/shm" if os.access("/dev/shm", os.W_OK) else None
    root = Path(tempfile.mkdtemp(prefix="omnigent-etc-", dir=parent))
    try:
        upper, work = root / "upper", root / "work"
        work.mkdir()
        for directory in SYSTEM_CONFIG_DIRS:
            (upper / directory).mkdir(parents=True)
            # Opaque: the machine's own files in this directory stay hidden.
            os.setxattr(upper / directory, "user.overlay.opaque", b"y")
        for relative, content in files.items():
            path = upper / relative
            if path.parent.name not in SYSTEM_CONFIG_DIRS or path.parent.parent != upper:
                raise ValueError(f"{relative!r} is not directly in {SYSTEM_CONFIG_DIRS}")
            path.write_text(content, encoding="utf-8")
        options = f"lowerdir=/etc,upperdir={upper},workdir={work},userxattr".encode()
        yield _BOOTSTRAP.format(options=options, run=run)
    finally:
        shutil.rmtree(root, ignore_errors=True)
