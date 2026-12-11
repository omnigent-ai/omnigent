"""Read-only preflight diagnostics; this module never starts a build engine."""

from __future__ import annotations

import os
import stat
import sys
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class BuildHost:
    """Observed prerequisites, without treating metadata as an execution probe."""

    platform: str
    backend: str
    user_namespaces: bool = False
    subordinate_uids: bool = False
    subordinate_gids: bool = False
    newuidmap: bool = False
    newgidmap: bool = False
    apparmor_allowance: bool = False
    snapshotters: tuple[str, ...] = ()
    agent_budget: bool = False
    launcher_verified: bool = False


def docker_build_diagnostics(host: BuildHost) -> tuple[str, ...]:
    """List every missing prerequisite, always retaining the absent-engine reason."""
    reasons = []
    if not host.platform.startswith("linux"):
        reasons.append("Docker builds require Linux; use a Linux runner.")
    if host.backend != "linux_bwrap":
        reasons.append("Docker builds require sandbox.type=linux_bwrap.")
    if host.platform.startswith("linux"):
        for present, message in (
            (
                host.user_namespaces,
                "Unprivileged user namespaces are disabled or unverified; "
                "ask the administrator to allow them for the trusted runner.",
            ),
            (
                host.subordinate_uids,
                "No subordinate UID range was found for the runner; "
                "ask the administrator to allocate /etc/subuid entries.",
            ),
            (
                host.subordinate_gids,
                "No subordinate GID range was found for the runner; "
                "ask the administrator to allocate /etc/subgid entries.",
            ),
            (
                host.newuidmap,
                "newuidmap is missing or not confirmed usable from metadata; "
                "a trusted mapper and a permitted privilege transition are required.",
            ),
            (
                host.newgidmap,
                "newgidmap is missing or not confirmed usable from metadata; "
                "a trusted mapper and a permitted privilege transition are required.",
            ),
            (
                host.apparmor_allowance,
                "AppArmor user-namespace permission is restricted or unverified; "
                "a loaded allowance for the trusted build launcher is required.",
            ),
            (
                bool(host.snapshotters),
                "Snapshot storage is unverified; a usable overlayfs, fuse-overlayfs "
                "or native store must be established before builds can run.",
            ),
            (
                host.launcher_verified,
                "Trusted build launcher permissions are unverified; "
                "an attested launcher is required before builds can run.",
            ),
            (
                host.agent_budget,
                "No verified delegated cgroup v2 agent budget is attached; "
                "the runner must provide shared CPU, memory and process accounting.",
            ),
        ):
            if not present:
                reasons.append(message)
    reasons.append("This release does not include a Docker build engine.")
    return tuple(reasons)


def _read(root: Path, name: str) -> str | None:
    try:
        with (root / name).open() as source:
            text = source.read(1024 * 1024 + 1)
        return text if len(text) <= 1024 * 1024 else None
    except (OSError, UnicodeError):
        return None


def _positive(value: str | None) -> bool:
    try:
        return value is not None and int(value.strip()) > 0
    except ValueError:
        return False


def _optional_switch(root: Path, name: str, allowed: str) -> bool:
    text = _read(root, name)
    if text is not None:
        return text.strip() == allowed
    try:
        (root / name).lstat()
    except FileNotFoundError:
        return True
    except OSError:
        pass
    return False


def _has_range(text: str | None, account: str, uid: int) -> bool:
    for line in (text or "").splitlines():
        parts = line.split(":")
        if len(parts) == 3 and parts[0] in {account, str(uid)}:
            if parts[1].isdigit() and _positive(parts[2]):
                return True
    return False


def _mapping_helper(root: Path, name: str, search_path: str) -> bool:
    for directory in search_path.split(os.pathsep):
        if not directory.startswith("/"):
            continue
        try:
            mode = (root / directory.lstrip("/") / name).stat()
        except OSError:
            continue
        # File capabilities cannot be established from path/mode metadata alone.
        return (
            stat.S_ISREG(mode.st_mode)
            and mode.st_uid == 0
            and bool(mode.st_mode & stat.S_ISUID)
            and bool(mode.st_mode & stat.S_IXOTH)
            and not mode.st_mode & 0o022
        )
    return False


def inspect_build_host(
    backend: str,
    *,
    root: Path = Path("/"),
    platform: str | None = None,
    uid: int | None = None,
    account: str | None = None,
    search_path: str | None = None,
) -> BuildHost:
    """Read host metadata without probing namespaces, helpers, mounts or services."""
    platform = sys.platform if platform is None else platform
    if not platform.startswith("linux"):
        return BuildHost(platform, backend)
    uid = os.getuid() if uid is None else uid
    if account is None:
        # NSS lookups may contact a directory service; inspect only local files.
        account = str(uid)
        for line in (_read(root, "etc/passwd") or "").splitlines():
            fields = line.split(":")
            if len(fields) >= 4 and fields[2] == str(uid):
                account = fields[0]
                break
    search_path = os.defpath if search_path is None else search_path
    namespaces = _read(root, "proc/sys/user/max_user_namespaces")
    status = _read(root, "proc/self/status")
    can_elevate = status is not None and "NoNewPrivs:\t0" in status
    # No launcher, storage destination or agent budget binding is verified yet.
    return BuildHost(
        platform=platform,
        backend=backend,
        user_namespaces=_positive(namespaces)
        and _optional_switch(root, "proc/sys/kernel/unprivileged_userns_clone", "1"),
        subordinate_uids=_has_range(_read(root, "etc/subuid"), account, uid),
        subordinate_gids=_has_range(_read(root, "etc/subgid"), account, uid),
        newuidmap=can_elevate and _mapping_helper(root, "newuidmap", search_path),
        newgidmap=can_elevate and _mapping_helper(root, "newgidmap", search_path),
        apparmor_allowance=_optional_switch(
            root, "proc/sys/kernel/apparmor_restrict_unprivileged_userns", "0"
        ),
    )
