"""Trusted setup inside RootlessKit, before admitting any workload code.

This file is staged privately and runs without importing the agent workspace.
"""

from __future__ import annotations

import ctypes
import json
import os
import subprocess
import sys
from pathlib import Path

_NEW_USER = 0x10000000
_NEW_MOUNT = 0x00020000
_NEW_NETWORK = 0x40000000
_NEW_CGROUP = 0x02000000


def _check(result: int, operation: str) -> None:
    if result != 0:
        raise OSError(ctypes.get_errno(), operation)


def _identity_map(name: str) -> str:
    # A range cannot cross the parent's discontiguous subordinate-ID mappings.
    return "".join(
        f"{first} {first} {count}\n"
        for first, _host, count in (
            line.split() for line in Path(f"/proc/self/{name}").read_text().splitlines()
        )
    )


def _run(*arguments: str) -> None:
    subprocess.run(arguments, check=True, stdin=subprocess.DEVNULL)


def _network(identifier: int) -> None:
    _run("ip", "link", "add", "omni-uplink", "type", "veth", "peer", "name", "omni-engine")
    _run("ip", "link", "set", "omni-engine", "netns", str(identifier))
    _run("ip", "addr", "add", "192.0.2.1/30", "dev", "omni-uplink")
    _run("ip", "link", "set", "omni-uplink", "up")
    prefix = ("nsenter", f"--net=/proc/{identifier}/ns/net", "--")
    _run(*prefix, "ip", "link", "set", "lo", "up")
    _run(*prefix, "ip", "link", "set", "omni-engine", "name", "eth0")
    _run(*prefix, "ip", "addr", "add", "192.0.2.2/30", "dev", "eth0")
    _run(*prefix, "ip", "link", "set", "eth0", "up")
    _run(*prefix, "ip", "route", "add", "default", "via", "192.0.2.1")
    Path("/proc/sys/net/ipv4/ip_forward").write_text("1\n")
    _run("iptables", "-t", "nat", "-A", "POSTROUTING", "-s", "192.0.2.0/30", "-j", "MASQUERADE")
    # RootlessKit's port driver connects to its own loopback, one namespace out.
    _run("sysctl", "-w", "net.ipv4.conf.all.route_localnet=1")
    _run(
        "iptables",
        "-t",
        "nat",
        "-A",
        "OUTPUT",
        "-d",
        "127.0.0.1",
        "-j",
        "DNAT",
        "--to-destination",
        "192.0.2.2",
    )
    _run("iptables", "-t", "nat", "-A", "POSTROUTING", "-o", "omni-uplink", "-j", "MASQUERADE")
    _run(*prefix, "sysctl", "-w", "net.ipv4.conf.eth0.route_localnet=1")
    _run(
        *prefix,
        "iptables",
        "-t",
        "nat",
        "-A",
        "PREROUTING",
        "-i",
        "eth0",
        "-d",
        "192.0.2.2",
        "-j",
        "DNAT",
        "--to-destination",
        "127.0.0.1",
    )


def main() -> None:
    settings = json.loads(Path(sys.argv[1]).read_text())
    libc = ctypes.CDLL(None, use_errno=True)
    data = settings["data"]
    _check(
        libc.mount(
            b"tmpfs",
            os.fsencode(data),
            b"tmpfs",
            2 | 4,
            b"size=2147483648,nr_inodes=131072,mode=0700",
        ),
        "Docker private storage",
    )
    for name in ("run", "home", "tmp", "pins"):
        (Path(data) / name).mkdir()
    uid_map, gid_map = _identity_map("uid_map"), _identity_map("gid_map")
    _check(libc.prctl(4, 1, 0, 0, 0), "namespace setup ownership")
    ready_read, ready_write = os.pipe()
    start_read, start_write = os.pipe()
    identifier = os.fork()
    if identifier == 0:
        os.close(ready_read)
        os.close(start_write)
        _check(
            libc.unshare(_NEW_USER | _NEW_MOUNT | _NEW_NETWORK | _NEW_CGROUP),
            "Docker child namespaces",
        )
        os.write(ready_write, b"1")
        os.close(ready_write)
        if os.read(start_read, 1) != b"1":
            raise RuntimeError("Docker namespace setup was interrupted")
        os.close(start_read)
        environment = {
            "PATH": settings["path"],
            "HOME": f"{data}/home",
            "XDG_RUNTIME_DIR": f"{data}/run",
            "TMPDIR": f"{data}/tmp",
            "ROOTLESSKIT_STATE_DIR": settings["rootless"],
            "DOCKER_BUILDKIT_RUNC_COMMAND": settings["guard"],
        }
        command = [settings["dockerd"], "--rootless", "--config-file", settings["daemon_config"]]
        os.execve(command[0], command, environment)
    os.close(ready_write)
    os.close(start_read)
    try:
        if os.read(ready_read, 1) != b"1":
            raise RuntimeError("Docker child failed to create its namespaces")
        Path(f"/proc/{identifier}/setgroups").write_text("deny\n")
        Path(f"/proc/{identifier}/uid_map").write_text(uid_map)
        Path(f"/proc/{identifier}/gid_map").write_text(gid_map)
        _network(identifier)
        os.write(start_write, b"1")
    finally:
        os.close(ready_read)
        os.close(start_write)
    _, status = os.waitpid(identifier, 0)
    raise SystemExit(os.waitstatus_to_exitcode(status))


if __name__ == "__main__":
    main()
