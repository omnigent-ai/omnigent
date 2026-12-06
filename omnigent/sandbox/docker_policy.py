"""Admission for the supported Docker Engine API and host bind mounts."""

from __future__ import annotations

import copy
import json
import re
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

from omnigent.inner.sandbox import SandboxPolicy
from omnigent.sandbox.docker_paths import docker_control_root

_IDENTIFIER = r"[a-zA-Z0-9][a-zA-Z0-9_.:@+-]*"
_IMAGE = r"[a-zA-Z0-9][a-zA-Z0-9_.:@+/-]*"
_ROUTES = {
    "GET": [
        r"/_ping",
        r"/version",
        r"/info",
        r"/events",
        r"/containers/json",
        rf"/containers/{_IDENTIFIER}/(?:json|logs)",
        rf"/exec/{_IDENTIFIER}/json",
        r"/images/json",
        rf"/images/{_IMAGE}/json",
        r"/images/get",
        rf"/images/{_IMAGE}/get",
        r"/volumes",
        rf"/volumes/{_IDENTIFIER}",
    ],
    "HEAD": [r"/_ping"],
    "POST": [
        r"/containers/create",
        rf"/containers/{_IDENTIFIER}/(?:start|stop|restart|kill|wait|attach|exec)",
        rf"/exec/{_IDENTIFIER}/start",
        r"/build",
        r"/session",
        r"/grpc",
        r"/images/create",
        r"/images/load",
        rf"/images/{_IMAGE}/tag",
        r"/volumes/create",
    ],
    "DELETE": [
        rf"/containers/{_IDENTIFIER}",
        rf"/images/{_IMAGE}",
        rf"/volumes/{_IDENTIFIER}",
    ],
}
_SAFE_HOST_FIELDS = {
    "AutoRemove",
    "Binds",
    "CapDrop",
    "ConsoleSize",
    "CgroupnsMode",
    "ContainerIDFile",
    "Dns",
    "DnsOptions",
    "DnsSearch",
    "ExtraHosts",
    "Init",
    "LogConfig",
    "Mounts",
    "NetworkMode",
    "OomScoreAdj",
    "PortBindings",
    "PublishAllPorts",
    "ReadonlyRootfs",
    "RestartPolicy",
    "ShmSize",
    "Tmpfs",
    "Ulimits",
    "VolumeDriver",
}
_CONTAINER_FIELDS = {
    "Hostname",
    "Domainname",
    "User",
    "AttachStdin",
    "AttachStdout",
    "AttachStderr",
    "ExposedPorts",
    "Tty",
    "OpenStdin",
    "StdinOnce",
    "Env",
    "Cmd",
    "Healthcheck",
    "ArgsEscaped",
    "Image",
    "Volumes",
    "WorkingDir",
    "Entrypoint",
    "NetworkDisabled",
    "MacAddress",
    "OnBuild",
    "Labels",
    "StopSignal",
    "StopTimeout",
    "Shell",
    "HostConfig",
    "NetworkingConfig",
    "Annotations",
}


def _fields(value: dict[str, Any], allowed: set[str]) -> None:
    # Go's decoder accepts case-insensitive struct fields; inspect exact spellings.
    if not isinstance(value, dict) or set(value) - allowed:
        raise ValueError("Unsupported Docker request fields or field spelling")


def strict_json(data: bytes) -> dict[str, Any]:
    """Reject duplicate fields rather than disagreeing with Docker's decoder."""

    def unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        value: dict[str, Any] = {}
        names: set[str] = set()
        for key, item in pairs:
            if key.casefold() in names:
                raise ValueError(f"Duplicate Docker JSON field: {key}")
            names.add(key.casefold())
            value[key] = item
        return value

    value = json.loads(data, object_pairs_hook=unique)
    if not isinstance(value, dict):
        raise ValueError("Docker request must be a JSON object")
    return value


class DockerPolicy:
    """Bind one private engine endpoint to an immutable workload policy."""

    def __init__(self, policy: SandboxPolicy, cwd: Path) -> None:
        self.policy = policy
        self.cwd = cwd.resolve()

    def bind(self, source: str, destination: str, readonly: bool) -> dict[str, Any]:
        path = Path(source)
        if not path.is_absolute() or ".." in path.parts:
            raise ValueError("Docker bind sources must be absolute sandbox paths")
        control = docker_control_root()
        if path == control or path.is_relative_to(control) or control.is_relative_to(path):
            raise ValueError("Docker engine control paths cannot be mounted into workloads")
        if not destination.startswith("/") or ".." in Path(destination).parts:
            raise ValueError("Docker mount destinations must be absolute container paths")
        if destination == "/" or destination.startswith("/.omnigent-runtime"):
            raise ValueError("Docker mount destination is reserved")
        readable = [self.cwd, *(self.policy.read_roots or []), *self.policy.write_roots]
        writable = self.policy.write_roots
        files = self.policy.write_files
        if (
            not any(path == root or path.is_relative_to(root) for root in readable)
            and path not in files
        ):
            raise ValueError("Docker bind source is outside the sandbox filesystem grants")
        if any(
            path == hidden or path.is_relative_to(hidden)
            for hidden in [
                *(self.policy.mask_paths or []),
                *(self.policy.credential_source_paths or []),
            ]
        ):
            raise ValueError("Docker bind source is masked by the sandbox")
        can_write = path in files or any(
            path == root or path.is_relative_to(root) for root in writable
        )
        return {
            "source": str(path),
            "destination": destination,
            "readonly": readonly or not can_write,
        }

    def admit(
        self, method: str, target: str, body: bytes
    ) -> tuple[str, bytes, list[dict[str, Any]]]:
        """Validate API authority while retaining standard Docker transports."""
        parts = urlsplit(target)
        if (
            parts.scheme
            or parts.netloc
            or parts.fragment
            or "%" in parts.path
            or ".." in parts.path
        ):
            raise ValueError("Invalid Docker API target")
        path = re.sub(r"^/v[0-9]+\.[0-9]+(?=/)", "", parts.path)
        if not any(re.fullmatch(pattern, path) for pattern in _ROUTES.get(method, [])):
            raise ValueError(f"Docker sandbox does not support {method} {path}")
        query = parse_qs(parts.query, keep_blank_values=True)
        if path == "/build":
            for name in ("networkmode", "securityopt", "extrahosts", "entitlements"):
                allowed = {"", "default", "none"} if name == "networkmode" else {"", "default"}
                if any(value not in allowed for value in query.get(name, [])):
                    raise ValueError(f"Docker build option {name} is unavailable in the sandbox")
            if any(value not in {"", "2"} for value in query.get("version", [])):
                raise ValueError("Docker sandbox requires the managed BuildKit builder")
        mounts: list[dict[str, Any]] = []
        if method == "POST" and path == "/containers/create":
            request = strict_json(body)
            request, mounts = self._container(request)
            body = json.dumps(request).encode()
        elif method == "POST" and path.endswith("/exec"):
            request = strict_json(body)
            _fields(
                request,
                {
                    "AttachStdin",
                    "AttachStdout",
                    "AttachStderr",
                    "ConsoleSize",
                    "DetachKeys",
                    "Tty",
                    "Env",
                    "Cmd",
                    "Privileged",
                    "User",
                    "WorkingDir",
                },
            )
            if request.get("Privileged") or (
                request.get("User") and not isinstance(request["User"], str)
            ):
                raise ValueError("Privileged Docker exec is unavailable in the sandbox")
        elif method == "POST" and path == "/volumes/create":
            request = strict_json(body)
            _fields(request, {"Name", "Driver", "DriverOpts", "Labels"})
            if request.get("Driver") not in (None, "", "local") or request.get("DriverOpts"):
                raise ValueError("Docker sandbox volumes cannot use drivers or driver options")
        return path, body, mounts

    def _container(self, original: dict[str, Any]) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        request = copy.deepcopy(original)
        _fields(request, _CONTAINER_FIELDS)
        if request.get("Annotations"):
            raise ValueError("Docker sandbox does not accept user runtime annotations")
        networking = request.get("NetworkingConfig") or {}
        _fields(networking, {"EndpointsConfig"})
        endpoints = networking.get("EndpointsConfig") or {}
        if not isinstance(endpoints, dict) or set(endpoints) - {"bridge", "default"}:
            raise ValueError("Docker sandbox does not support custom network endpoints")
        host = request.setdefault("HostConfig", {})
        if not isinstance(host, dict):
            raise ValueError("Docker HostConfig must be an object")
        for name, value in host.items():
            if name == "MemorySwappiness" and value == -1:
                continue
            if name.casefold() in {"maskedpaths", "readonlypaths"} and value is not None:
                raise ValueError(f"Docker option {name} cannot override sandbox protection")
            if name not in _SAFE_HOST_FIELDS and value not in (None, False, 0, "", [], {}):
                raise ValueError(f"Docker option {name} is unavailable in the sandbox")
        if host.get("NetworkMode") not in (None, "", "default", "bridge", "none"):
            raise ValueError("Docker sandbox cannot join host or external networks")
        if host.get("CgroupnsMode") not in (None, "", "private"):
            raise ValueError("Docker sandbox requires private cgroup namespaces")
        if host.get("VolumeDriver") not in (None, "", "local"):
            raise ValueError("Docker sandbox requires local private volumes")
        logging = host.get("LogConfig") or {}
        _fields(logging, {"Type", "Config"})
        if logging.get("Type") not in (None, "", "json-file", "local", "none"):
            raise ValueError("Docker sandbox does not support external logging drivers")
        restart = host.get("RestartPolicy") or {}
        _fields(restart, {"Name", "MaximumRetryCount"})
        if restart.get("Name") not in (None, "", "no"):
            raise ValueError("Docker sandbox services cannot outlive their owning lease")
        if host.get("PublishAllPorts"):
            raise ValueError("Publish Docker ports explicitly on loopback")
        if host.get("PortBindings"):
            if not self.policy.allow_network:
                raise ValueError("Port publication requires sandbox network access")
            for bindings in host["PortBindings"].values():
                for binding in bindings or []:
                    _fields(binding, {"HostIp", "HostPort"})
                    if binding.get("HostIp") not in (None, "", "127.0.0.1"):
                        raise ValueError("Docker sandbox ports can only be published on loopback")
                    binding["HostIp"] = "127.0.0.1"
        mounts = []
        for index, value in enumerate(host.get("Binds") or []):
            fields = value.split(":")
            if len(fields) == 1 and fields[0].startswith("/"):
                if (
                    fields[0] == "/"
                    or fields[0].startswith("/.omnigent-runtime")
                    or ".." in Path(fields[0]).parts
                ):
                    raise ValueError("Docker anonymous volume destination is reserved")
                continue
            if len(fields) not in (2, 3):
                raise ValueError("Docker sandbox binds require source:destination[:ro|rw]")
            if len(fields) == 3 and fields[2] not in {"ro", "rw"}:
                raise ValueError("Docker sandbox does not support bind propagation overrides")
            if not fields[0].startswith("/") and re.fullmatch(_IDENTIFIER, fields[0]):
                continue
            mount = self.bind(fields[0], fields[1], len(fields) == 3 and fields[2] == "ro")
            mounts.append(mount)
            host["Binds"][index] = f"{fields[0]}:{fields[1]}:{'ro' if mount['readonly'] else 'rw'}"
        for value in host.get("Mounts") or []:
            _fields(
                value,
                {
                    "Type",
                    "Source",
                    "Target",
                    "ReadOnly",
                    "Consistency",
                    "BindOptions",
                    "VolumeOptions",
                },
            )
            if value.get("Type") == "bind":
                if value.get("BindOptions"):
                    raise ValueError("Docker sandbox does not support bind propagation overrides")
                mount = self.bind(value["Source"], value["Target"], bool(value.get("ReadOnly")))
                value["ReadOnly"] = mount["readonly"]
                mounts.append(mount)
            elif value.get("Type") == "volume":
                options = value.get("VolumeOptions") or {}
                _fields(options, {"NoCopy", "Labels", "Subpath"})
                if options.get("Subpath"):
                    raise ValueError("Docker sandbox volumes cannot use custom drivers")
            else:
                raise ValueError("Unsupported Docker sandbox mount type")
        host["SecurityOpt"] = ["no-new-privileges"]
        host["Runtime"] = "omnigent"
        return request, mounts
