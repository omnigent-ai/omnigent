# Pinned build tools

The runner-side `sandbox.build_tools` and `sandbox.build_tool_download` modules
prepare a verified Linux x86-64 tool cache. They have no activation caller:
`docker_build` still reports that the build engine is unavailable. This change
does not execute downloaded binaries, start background work, or access Docker.

The reviewed manifest in `build_tools.py` pins release URLs, compressed lengths
and SHA-256 hashes, and the length and SHA-256 of each selected executable:

| Program | Version | Distribution | Selected executable |
| --- | --- | --- | --- |
| BuildKit | v0.35.1 | `moby/buildkit` GitHub release | `bin/buildkitd` |
| runc | v1.5.2 | Included in that BuildKit release | `bin/buildkit-runc` |
| RootlessKit | v3.4.0 | `rootless-containers/rootlesskit` GitHub release | `rootlesskit` |
| Docker CLI | v29.10.1 | `download.docker.com/linux/static/stable/x86_64` | `docker/docker` |
| Buildx | v0.39.1 | `docker/buildx` GitHub release | `docker-buildx` |

The four distributions total 265,795,524 bytes (about 253 MiB); the five selected
executables total 223,121,133 bytes (about 213 MiB). Provisioning temporarily
needs space for one distribution as well as the staged executables. Updating a
pin creates a different generation; old generations are not automatically pruned.

All five programs use Apache-2.0. Their tagged upstream license files are
[BuildKit](https://github.com/moby/buildkit/blob/v0.35.1/LICENSE),
[runc](https://github.com/opencontainers/runc/blob/v1.5.2/LICENSE),
[RootlessKit](https://github.com/rootless-containers/rootlesskit/blob/v3.4.0/LICENSE),
[Docker CLI](https://github.com/docker/cli/blob/v29.10.1/LICENSE), and
[Buildx](https://github.com/docker/buildx/blob/v0.39.1/LICENSE).
Transitive components retain their own licenses and notices; the top-level
license does not replace them. Binary redistributors must preserve the upstream
notices and dependency license information. The BuildKit release publishes an
SBOM; its pinned source Dockerfile identifies the bundled runc version.

The future trusted runner caller must choose a private cache location outside
every agent write grant and keep it read-only or absent in the agent's mount
view. File ownership alone cannot separate processes running under the same UID.
It must provide the existing egress proxy's Unix socket, CA bundle and auth
token directly, never from workspace configuration or ambient proxy variables.
Every HTTPS request and redirect passes through that socket and its policy;
there is no direct-network fallback or automatic policy expansion. A denied
release host or redirect fails provisioning.

Provisioning holds a process lock, downloads into a private staging directory,
checks the distribution before reading it, and selects only pinned regular
files without extracting archive paths. It verifies every selected file before
publishing the complete generation. Reuse verifies file hashes and permissions
again and requires no network. Failed or partial responses publish nothing and
remove their staging directory. An abruptly killed process may leave a private
staging directory; it is never returned or reused. Corrupt generations refuse
reuse and stay untouched, preserving any paths held by existing consumers.
Remove a damaged generation only after its consumers have stopped. Unsafe links,
permissions or unexpected files also refuse reuse. Agent activation, the trusted
bootstrap and CLI acceptance are separate changes; no runtime load or new flag
is introduced here.

## Inactive OCI guard and engine policy

`build_policy` renders the existing agent seccomp rules in OCI format and fixes
the daemon configuration. The built-in Dockerfile frontend stays enabled;
`gateway.v0`, the containerd worker and CDI are disabled. The insecure entitlement
list is empty, including `network.host` and `security.insecure`. Process sandboxing
is mandatory. Storage is either the native copying store or verified overlayfs.

`build_oci_guard` is a standalone standard-library program for the later trusted
bootstrap to install read-only. For `run` it replaces the OCI bundle's seccomp
with the agent profile, clears every capability set, sets `noNewPrivileges`, and
uses the captured agent resource limits. It also hardens the separate process
file used by later `exec` calls. Runtime hooks and arbitrary namespace joins are
refused, and a private PID and mount namespace are required. Unsupported runtime
options fail instead of enabling a weaker mode.

The guard accepts the CLI emitted by the pinned BuildKit's go-runc v1.2.1. It
checks that bundle/process inputs stay in private builder state and refuses
linked or writable inputs. It opens only the literal pinned runc bytes from a
read-only mount and executes that verified descriptor, with rootless mode and a
private runtime root. Its environment contains fixed system search paths and
the private state paths, without inheriting daemon or agent environment values.
The literal runtime digest is checked against the distribution manifest by a
contract test because the copied guard cannot import application code.

There is still no bootstrap or activation caller. Before using these components,
the trusted bootstrap must install the guard under an isolated trusted Python
interpreter and supply its protected sibling `policy.json` containing `state`,
`runc`, `limits` and `seccomp`. The file and guard directory must be outside all
agent write grants. The daemon's `XDG_RUNTIME_DIR` must be within private builder
state, where go-runc writes its exec process files.

The later bootstrap must enforce the distinct builder UID, private PID namespace,
0700 state, protected 0600 agent socket and in-namespace cleanup, including failed
startup. It must prove the daemon's network namespace matches the filtered
agent's device/inode identity and differs from the runner's before allowing the
fixed relative `host` network provider. That provider is not permission to use
the host machine's network or grant the `network.host` entitlement. These
requirements and real CLI CI acceptance remain separate, inactive work.

## Inactive trusted bootstrap

Only pinned tools, protected runner source and an isolated interpreter run during
setup. RootlessKit uses the existing mapping helpers with `net=none`. The builder
gets a child user namespace whose UID 0 maps to outer UID 1; no inside ID maps
to the agent's outer UID 0. Verified builder-owned tool copies are mounted
read-only. The bootstrap and guard still require a protected, readable runner
interpreter and its import locations, outside all agent write grants.

The retained outer mapping reads Bubblewrap's own `--info-fd` namespace record
and opens the recorded child's network namespace. The runner validates that FD
and admits the supervisor with that independent identity. The supervisor and
builder must match it before the daemon starts. This proves the common sandbox
view's network; activation must admit the agent to that same view and start its
egress relay with the existing CA and credential proxy.

State, policy and socket stay builder-owned and private. A trusted supervisor
passes a connected socket FD; the agent needs no socket ownership or public
path. The outer mapping removes state on ordinary exit and startup failure.
Nothing activates this launcher yet. CI must prove real UID/signal/ptrace/write
isolation, mapped-owner cleanup, RUN restrictions and uncached allowed/blocked
HTTPS CLI builds before activation. Agent admission must drop all capabilities
and install the agent's seccomp; successful lifecycle and SIGKILL recovery also
belong to activation. The fresh kernel 5.4 run precedes real use.
