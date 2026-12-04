# Docker inside Linux sandboxes

Docker support is experimental and opt-in. A sandbox receives a private rootless
engine through the ordinary Docker CLI. Builds, containers, and `docker exec`
stack Omnigent's existing Linux seccomp filters on Docker's filters and retain
the sandbox's host filesystem and network restrictions. No KVM or microVM is used.

Enable it in an agent or terminal OS environment:

```yaml
os_env:
  type: caller_process
  sandbox:
    type: linux_bwrap
    docker: true
    write_paths: ["."]
```

Users do not need to set Docker environment variables or add harness settings.
The runner must satisfy the prerequisites below. Omnigent supplies `DOCKER_HOST`,
`DOCKER_CONFIG`, and `DOCKER_BUILDKIT`; no CLI wrapper or harness-specific Docker
tool is required. Install the CLI in a normal sandbox-visible executable path,
or explicitly grant its installation directory read access.

## Runner prerequisites

Run the runner as an unprivileged Linux account with subordinate UID/GID ranges
in `/etc/subuid` and `/etc/subgid`. Root execution is rejected. The kernel and
enclosing deployment must allow nested user, mount, network, PID, and cgroup
namespaces, seccomp, private procfs, tmpfs mounts, veth pairs, and namespaced NAT.
Restricted container deployments may prohibit these operations and are unsupported.

Provide compatible, trusted installations of:

- Docker CLI, dockerd, containerd, containerd-shim-runc-v2, docker-proxy, docker-init,
  and runc; install matching engine companion binaries together.
- Docker Buildx (`docker-buildx` on the runner's PATH).
- RootlessKit, newuidmap, newgidmap, and slirp4netns for network-enabled policies.
- Bubblewrap, libseccomp, iproute2 (`ip`), iptables, nsenter, and sysctl.
- A C compiler supporting `cc -static` and the matching static libc and headers.

Keep the Omnigent installation and these tools outside agent-writable paths.
Component installation, subordinate mappings, and cgroup delegation are operator
responsibilities. Omnigent does not install packages, alter the host daemon,
grant host capabilities, or fall back to a host engine socket.

Omnigent discovers usable cgroup delegation automatically. It first reads an
installed operator manifest, then looks for writable delegated ancestors of its
current cgroups. On cgroup v2 hosts without an existing delegation, it requests
a private delegated scope from the systemd user manager. The helper moves only
itself into that scope and enables the memory and pids controllers. It then
moves into the bounded service child and becomes the supervisor in place;
no process moves across the login session's ancestor cgroup. The runner needs access to its
user manager, normally through `/run/user/<uid>`; no user configuration is needed
when the host already provides that manager and delegates the controllers.

For older or restricted hosts, the administrator must provision delegation once
for the runner account. Install a JSON manifest at
`<python-environment>/share/omnigent/docker-cgroups.json` or
`/etc/omnigent/docker-cgroups.json`. It must be a regular file owned by root or
the runner account, outside agent-writable paths, with no group or world write
access. Symlinks and special files are rejected. For cgroup v2 its contents are:

```json
{"unified":"/sys/fs/cgroup/runner-docker"}
```

The delegated parent must have the memory and pids controllers enabled for its
children, permit process attachment and child creation, and support swap limits
and group OOM handling. Use the host service manager's delegation facilities;
do not make an entire controller hierarchy writable.

For cgroup v1, delegate one directory for each required controller:

```json
{"memory":"/sys/fs/cgroup/memory/runner-docker","pids":"/sys/fs/cgroup/pids/runner-docker","devices":"/sys/fs/cgroup/devices/runner-docker"}
```

The devices controller is needed for rootless runtime compatibility. The
advanced `OMNIGENT_DOCKER_CGROUPS` override remains available and takes precedence
over automatic discovery, but is unnecessary for users of a provisioned runner.
Omnigent does not use sudo or change global service-manager configuration.
Missing delegation, missing tools, unsupported kernel operations, and failed enforcement
probes refuse startup. An ordinary directory cannot impersonate a cgroup.

## Isolation and ownership

Each execution environment owns a separate engine, API admission endpoint, image
store, volumes, and builder state. SDK shell/file tools and inherited session
terminals use the session's persistent primary environment. A native harness
worker owns its engine for that worker's lifetime; separate workers or execution
environments need not share images. This does not create one global session daemon.
Adapters that already reject process confinement remain unsupported.
Host-native integrations registered with `sandbox.type: none` remain outside
this capability; Docker enablement here requires an Omnigent-contained worker.

RootlessKit establishes subordinate mappings. Bubblewrap projects the canonical
host grants and masks before trusted bootstrap enters a less privileged user
and mount namespace. Linux locks those inherited masks and read-only mounts,
including against nonrecursive rebinding. The engine cannot use its namespace
mount capabilities to reveal their host backing trees. Framework HOME, model,
and scratch grants are excluded from the Docker workload policy; mandatory
credential and control-socket denials still apply.

The agent sees only the admitted Unix endpoint and private writable Docker
configuration. Active Linux sandboxes reserve and hide the control directory,
including before any engine starts. Controls live in the account's private
`~/.omnigent-docker` directory, resolved from the account database independently
of worker HOME overrides and existing `~/.omnigent` permissions. The Linux account
must have an existing home whose parents cannot be written by other users.
Writable ancestors are pinned before masks are applied,
so a broad grant cannot rename a parent and move the mask. Unsafe ownership,
writable parents, or symlinks refuse startup. The home path must leave room for Docker's Unix socket names within the
kernel's path limit. Ambient host Docker Unix sockets are masked
for Docker-enabled policies. Bind sources must be explicitly granted paths;
control directories and their ancestors are rejected. The runtime pins bind
sources component by component without following symlinks, preserves recursive
masks, and enforces read-only grants independently of the requested mount mode.

Container creation selects the mandatory runtime. The embedded BuildKit worker
uses the same guard through `DOCKER_BUILDKIT_RUNC_COMMAND` and the managed PATH.
A static payload launcher installs the existing baseline and Bubblewrap BPF
filters after runtime setup and before executing image code. Exec takes the same
path. Docker's own seccomp remains installed. Payloads receive `no_new_privs`
and a reduced capability set without `CAP_NET_RAW` or `CAP_MKNOD`.

Every new engine must actually run a fresh container, exec, and uncached build
probe before becoming ready. These verify runtime admission, `no_new_privs`, and
the mandatory socket filter before the probe installs any filters itself.
An unavailable guard or incompatible builder fails startup. Engine readiness and
all enforcement probes share one 180-second startup deadline.

The complete engine/proxy/helper subtree is bounded to 3 GiB memory and 512
processes, with swap constrained where supported. Image layers, caches, logs,
and volumes use VFS storage on a parent-owned 2 GiB tmpfs with 131072 inodes.
That tmpfs is locked against resizing by the engine. Only the service's own
cgroup leaves are exposed, read-only. Workload `/sys` is a private minimal tree.

Network-enabled engines use a private veth/NAT path through RootlessKit and
slirp4netns. Network-disabled engines have no external route, including for
pulls, build steps, and remote inputs. Explicit published ports bind the host's
IPv4 loopback interface; wildcard or external bindings are rejected. Forwarding
across the engine namespace occurs entirely inside the private network namespaces.

Detached containers survive a shell call but stay owned by the execution
environment. Environment closure, owner exit, and service failure revoke the
endpoint and tear down the service. An independent pidfd-based reaper removes
empty cgroups and private state after normal exit or a crash. A changed Docker
OS policy replaces the session environment and discards its old state.
While inherited terminals borrow an engine, automatic helper restarts refuse
with an instruction to start a fresh session; they cannot silently replace the
engine behind a terminal's endpoint. Closing a terminal releases its borrow.

## Compatibility and limits

Supported operations include ordinary native-architecture builds, build context
upload, run, live read/write workspace binds, private named volumes, detached
containers, exec, stdin, TTY, logs, inspect, wait, stop, remove, image save/load, and
explicit loopback publication. The proxy preserves Docker streaming, attach,
and BuildKit session/gRPC transports. It admits a restricted Engine API subset;
unsupported requests receive a policy error. Request bodies are limited to
64 MiB with at most 32 simultaneous broker connections.
Admission metadata is separately capped at 4096 container-creation records and
16 MiB per environment, with at most 64 KiB in one bind record. Reaching a cap
requires a fresh environment. Writable client configuration and ordinary
workspace/scratch files retain their existing host storage semantics.

The following combinations fail rather than broaden the effective policy:

- Copy-on-write paths, HTTP egress rules, credential proxies, SSH brokers, and
  TCP egress brokers. Docker currently supports unrestricted or disabled egress.
- Privileged execution, added capabilities, devices, host/external namespaces,
  alternate runtimes, external volume/log drivers, propagation overrides,
  custom networks, restart policies, and arbitrary builder drivers.

Claude's contained worker installs a model-only egress relay even when the
original sandbox has no explicit HTTP rules. Its Docker engine remains offline
and cannot use Docker to bypass that denial. Load base images from approved
workspace archives before building; public registry pulls and network-dependent
build steps are unavailable in that configuration. Explicit HTTP egress rules
remain unsupported with Docker. Other harnesses retain the configured unrestricted
or disabled network policy.

Host Docker login state and credential helpers are not imported. Start with
public registries or preloaded images. Explicit registry credentials, signal or
cancellation edge cases, large contexts, cross-architecture emulation, Compose,
Testcontainers, GPU workloads, Swarm, and arbitrary BuildKit frontends
have no compatibility claim yet. Some images depend on syscalls or `/sys`
interfaces denied by the default sandbox and will fail.

The tested Linux configuration uses kernel 5.4, Bubblewrap 0.4.0, RootlessKit
2.3.4, slirp4netns 0.4.3, Docker engine/CLI 29.10.1, Buildx 0.39.1, containerd
1.7.27, runc 1.5.3, and delegated cgroup v1 controllers. CLI 20.10.22 also
negotiated and ran against that private engine. Worker validation used OpenAI
Agents SDK 0.13.6, Claude Agent SDK 0.2.121 with Claude Code 2.1.212, and Codex
CLI 0.142.0, with authenticated headless validation on 0.146.0. Cgroup v2 has an implementation
but has not been exercised on a real runner in this validation.

This remains a shared-kernel security boundary. The kernel, Docker, BuildKit,
runc, RootlessKit, networking helpers, and Omnigent's trusted service code are
part of its trusted computing base. Existing sandbox hidden-file scan limits
still apply; masking is not a complete inventory of secrets. It does not
protect against unknown kernel/runtime vulnerabilities. Production rollout
needs an independent review and a pinned component matrix. Stop existing
services before component upgrades; startup probes do not establish complete
future-version compatibility or make hot replacement safe.

## Verification

On a dedicated, provisioned Linux test account, run the focused non-browser lane:

```sh
OMNIGENT_TEST_DOCKER=1 uv run --no-sync pytest \
  tests/inner/sandbox/test_docker_integration.py \
  tests/inner/sandbox/test_docker_mounts.py \
  tests/inner/sandbox/test_docker_lifecycle.py --reruns 0 -q
uv run --no-sync pytest tests/inner/sandbox/test_docker_limits.py \
  tests/inner/sandbox/test_docker_policy.py \
  tests/inner/sandbox/test_docker_cleanup.py \
  tests/runner/test_docker.py tests/inner/test_harness_sandbox_decoding.py \
  tests/cli/test_host_daemon_env.py --reruns 0 -q
```

The real Docker lane covers builds, run/exec, live binds, masks, read-only host
grants, private volumes, stdin, endpoint isolation, network denials, loopback-only
publication, and normal/crash cleanup. A trusted namespace probe also tests locked
mounts and the actual storage size/inode bounds with the engine's mount authority.
Malformed HTTP is sent to the real broker, with a valid create/delete control.
Adversarial cases replace granted-root ancestors with symlinks, deny access to
later terminal sockets despite broad temporary-directory grants, and kill an
owner while startup attestation is blocked. Inherited terminals must run an
SDK-built image without owning or closing the session's engine.
Deliberately omitting runtime, exec, or BuildKit enforcement must refuse readiness.

The full CLI lane additionally runs the installed OpenAI Agents SDK, Claude Code,
and Codex workers against a scripted local model. It uses a passive static syscall
probe that never installs its own filters. Build RUN, root/non-root run, TTY, and
exec must already have the default denials. A normal daemon-backed CLI session
checks relative grants, a stock older Docker CLI, state between shell calls, and
cleanup when the headless turn completes, followed by `omnigent stop` for the
background daemon/server. A headless `-p` invocation intentionally stops its
runner before returning; Docker state lasts for that runner’s lifetime.

```sh
OMNIGENT_TEST_DOCKER=1 uv run --no-sync pytest \
  tests/e2e/test_docker_sandbox_cli.py --reruns 0 -q
```

This lane requires the runner prerequisites above, installed Claude Code and
Codex CLIs, and the stock compatibility CLI at `/usr/bin/docker`. Claude's local
fake provider requires verified HTTPS on loopback port 443: grant the test process
permission to bind it, or pass an already listening inherited descriptor through
`OMNIGENT_TEST_HTTPS_FD`. Run in an isolated test namespace without operator-managed
Claude settings. Do not edit the machine's managed settings to run a test.
Only model responses are mocked; Docker and worker processes remain real.
To avoid registry quotas in these tests, the test operator may set
`OMNIGENT_TEST_DOCKER_IMAGE_ARCHIVE` to an approved `docker save` archive containing
`busybox:1.37`. The tests load it through the sandbox's ordinary Docker CLI.
This input is only for test setup; feature users need no additional settings.

Coverage instrumentation does not follow the isolated Python subprocesses and
staged standalone runtime files. Use the actual process tests and deliberate
enforcement faults to assess those paths; their low instrumented coverage is not
an estimate of how much runtime behavior was exercised.

For a manual check, start an enabled sandbox and create these two workspace files:

```sh
printf 'sandbox check\n' > message.txt
cat > Dockerfile <<'EOF'
FROM busybox:1.37
COPY message.txt /message.txt
RUN cat /message.txt
CMD ["cat", "/message.txt"]
EOF
docker build --no-cache -t sandbox-demo .
docker run --rm sandbox-demo
docker run --rm -v "$PWD:/work" sandbox-demo sh -c 'echo live > /work/created.txt'
cat created.txt
docker run --rm --privileged sandbox-demo
```

The build and first container print `sandbox check`, `created.txt` contains
`live`, and the privileged request fails. With networking disabled, use an
already loaded image: registry pulls must fail. Close the owning environment
and confirm its Docker endpoint stops accepting connections.
