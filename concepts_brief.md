# Docker inside the Omnigent Linux sandbox

* **Status:** Experimental implementation, opt-in with `os_env.sandbox.docker: true`.
* **Scope:** Linux runners; no KVM, microVM, macOS, or Windows support.
* **Operator guide:** [Setup, limits, and verification](docs/DOCKER_SANDBOX.md).

## Requirements and implementation

| Requirement | Implementation | Remaining caveat |
| --- | --- | --- |
| Generic `docker build` and `docker run` | Unmodified CLI and Buildx connect to a private Engine API admission endpoint. Standard streaming, attach, stdin, and BuildKit session/gRPC transports are preserved. | Restricted API subset and a tested component matrix, rather than arbitrary Docker compatibility. |
| Default sandbox profile on workloads | A mandatory OCI guard prepends a static launcher that stacks existing Omnigent baseline and Bubblewrap BPF on Docker's filters for build, run, and exec. It forces no_new_privs and reduced capabilities. | Some images need forbidden syscalls or sysfs interfaces. |
| No additional host authority | Rootless engine, locked inherited filesystem projection, pinned bind sources, protected controls, private network namespaces, scoped ports, and mandatory workload admission. | Shared kernel; trusted kernel/runtime/helper vulnerabilities remain outside the guarantee. |
| Harness independence | Shared OS environments and native launchers inject Docker transport configuration. SDK tools retain a persistent policy-bound environment. | Harness adapters that cannot enforce existing process confinement remain unsupported. Full CLI coverage uses installed OpenAI SDK, Claude Code, and Codex workers with a scripted model; other adapters use deterministic substitute workers. |
| Linux cloud VM deployment | User namespaces and subordinate mappings; VFS on bounded tmpfs; delegated service cgroups. No hardware virtualization. | Restricted pods/VMs can prohibit prerequisites. Such configurations fail startup. |
| No user environment setup | The runner supplies Docker transport settings and discovers an installed cgroup manifest or existing delegation, then requests a systemd user scope when needed. | Older or restricted hosts can require one-time administrator provisioning; missing enforceable limits refuse startup. |
| Preserve stricter policy | Canonical workload snapshot excludes framework grants and retains mandatory denials. Network disabled covers engine, builder, and payloads. | COW, HTTP egress rules, credential proxies, SSH brokers, and TCP brokers are explicitly rejected in this version. |
| Private state and lifecycle | Separate engine state per execution environment; startup enforcement probes; cgroup limits; owner pidfds, parent-death handling, and independent cleanup. Policy changes discard old Docker state. | No shared mutable cache or crash recovery/reconnection to old engines. Separate native workers may own separate engines. |

## Architecture

```mermaid
flowchart TD
    Agent[Claude Code / Codex / SDK tools / terminal]
    CLI[Standard Docker CLI in existing sandbox]
    Broker[Private Unix Engine API admission]
    Engine[Rootless Docker engine and embedded BuildKit]
    Guard[Mandatory OCI runtime guard]
    Runtime[Real runc performs container setup]
    Payload[Static launcher installs sandbox BPF, then executes image code]
    Files[Locked inherited host grants and masks]
    Network[Private network namespace and RootlessKit]
    Agent --> CLI --> Broker --> Engine --> Guard --> Runtime --> Payload
    Files --> Engine
    Engine --> Network
```

The engine needs namespace and mount syscalls that remain denied to payloads.
Trusted bootstrap first creates the filtered Bubblewrap view, then crosses into
a less privileged user/mount namespace. Linux locks inherited mounts at that
transition. This protects masks and read-only grants from the engine's mount
capabilities. A fresh inner network namespace belongs to that user namespace;
a private veth/NAT path connects it to RootlessKit. Port forwarding crosses this
extra hop within private namespaces and binds only host IPv4 loopback.

The admission broker forces the managed runtime and rejects unsupported host
authority. It records approved user bind sources. The runtime opens each source
component with O_PATH and O_NOFOLLOW, recursively binds the pinned filtered view,
and preserves read-only scope. Control-directory ancestors cannot be exported.
The runtime's launcher preserves Docker seccomp and adds Omnigent's existing
filters only after namespace/mount setup. Exec receives the same treatment.

The embedded builder uses DOCKER_BUILDKIT_RUNC_COMMAND plus a managed PATH.
Every engine startup must execute a fresh run, exec, and uncached build proving
runtime admission, no_new_privs, and socket filtering before readiness. This
upstream hook is not a permanent public compatibility contract; component
upgrades still need a pinned validation matrix and retirement of old services.

## Host authority and limits

Agent commands, requests, Dockerfiles, images, frontends, and workspace contents
are untrusted. The broker, bootstrap, guard, engine, runtime, RootlessKit,
networking helpers, and kernel form the trusted computing base. Docker adds
private container/image filesystems but must not add authority over host files,
credentials, sockets, processes, devices, or other sandbox controls. The engine's
filtered host view is protected independently of the payload's syscall filter.

Each service has 3 GiB memory and 512 process limits. Layers, caches, volumes,
and logs use a locked 2 GiB tmpfs with 131072 inodes and the VFS storage driver.
Cgroup v1 requires memory, pids, and devices delegation. Cgroup v2 requires
unified delegation with the necessary controllers and swap/OOM interfaces.
The payload has a synthetic minimal /sys and only its scoped read-only cgroup
view. The trusted outer service owns resource enforcement.

The implementation supports unrestricted or disabled egress. Claude’s model-only relay keeps its Docker engine offline; load base images from workspace archives. Host Docker login
state is not imported. Start with public or preloaded images. Explicit registry
credentials, custom builders/networks, Compose, Testcontainers, GPU workloads,
Swarm, cross-architecture emulation, and full interactive signal/cancellation
semantics remain outside the compatibility claim. Existing hidden-file scan
semantics remain; they are not a complete inventory of secrets.

## Validation and release boundary

The maintained real-process lane is
[Docker integration coverage](tests/inner/sandbox/test_docker_integration.py).
It exercises an actual Linux engine and ordinary CLI, while deterministic agent
executables exercise real harness launch adapters without a model dependency.
[Full CLI coverage](tests/e2e/test_docker_sandbox_cli.py) runs installed SDK and
vendor workers against a scripted model and a passive syscall probe.
[Admission/runtime tests](tests/inner/sandbox/test_docker_policy.py) cover raw
request rejection, JSON decoder ambiguity, policy propagation, pinned source
identity, reserved controls, and prerequisite errors.
[Adversarial binds](tests/inner/sandbox/test_docker_mounts.py) exercise replaced
grant ancestors against a real engine; [startup ownership](tests/inner/sandbox/test_docker_lifecycle.py)
checks that owner death interrupts blocked attestation and reaps workloads.
[Runner coverage](tests/runner/test_docker.py) covers persistent SDK ownership
and policy replacement; existing harness decoding and COW ownership scenarios
also remain relevant.

Validation targets build/run/exec, live binds, masks, read-only grants, engine
mount authority, named volumes, detached state, stdin, disabled network for
payloads and pulls, cross-sandbox endpoint isolation, loopback publication,
harness launch adapters, SDK image persistence, and normal/crash cleanup.
See the operator guide for the actual tested versions and commands. The cgroup
v2 branch and other architectures still require a real runner lane. Tests do
not establish immunity to unknown kernel/runtime escapes or substitute for an
independent security review.

## Upstream source research

These pinned snapshots explain mechanisms; they are not recommended component
versions. The implementation is validated separately on the versions recorded
in the operator guide.

| Observation | Evidence | Consequence |
| --- | --- | --- |
| Docker supports a configured runtime executable. | Moby v28.5.2 [runtime setup](https://github.com/moby/moby/blob/89c5e8fd66634b6128fc4c0e6f1236e2540e46e0/daemon/runtime_unix.go#L124). | A small OCI runtime guard can sit before the real runc without initially forking Docker. |
| Docker's daemon seccomp setting is a default that requests can override. | Moby [WithSeccomp](https://github.com/moby/moby/blob/89c5e8fd66634b6128fc4c0e6f1236e2540e46e0/daemon/seccomp_linux.go#L19) handles unconfined, privileged, and request profiles before the daemon default. | A daemon configuration alone cannot make the profile mandatory. |
| The inspected embedded BuildKit executor selects its own runtime command. | Moby [newExecutor](https://github.com/moby/moby/blob/89c5e8fd66634b6128fc4c0e6f1236e2540e46e0/builder/builder-next/executor_linux.go#L56) chooses runc, with a DOCKER_BUILDKIT_RUNC_COMMAND override. | Docker's default-runtime setting is insufficient for builds. The override is explicitly marked temporary/testing in this source. |
| Standalone BuildKit also supports a selected OCI executable. | BuildKit v0.25.0 [worker setup](https://github.com/moby/buildkit/blob/14d1ccb56dbc5e1748c73cda77af2a61a5c3603a/worker/runc/runc.go#L59). Its [executor](https://github.com/moby/buildkit/blob/14d1ccb56dbc5e1748c73cda77af2a61a5c3603a/executor/runcexecutor/executor.go#L64) otherwise tries buildkit-runc and runc. | A managed standalone builder can use the same guard, but connecting it must preserve ordinary docker build behavior. |
| BuildKit creates its own workload seccomp profile. | Its [security setup](https://github.com/moby/buildkit/blob/14d1ccb56dbc5e1748c73cda77af2a61a5c3603a/executor/oci/spec_linux.go#L55) and [default profile](https://github.com/moby/buildkit/blob/14d1ccb56dbc5e1748c73cda77af2a61a5c3603a/executor/oci/spec_linux.go#L183). Moby's inspected vendored BuildKit v0.25.2 has the same relevant paths. | Do not assume Docker's custom seccomp default reaches Dockerfile RUN instructions. |
| runc installs workload seccomp after root filesystem setup and before payload execution. | runc v1.3.3 [standard init](https://github.com/opencontainers/runc/blob/d842d7719497cc3b774fd71620278ac9e17710e0/libcontainer/standard_init_linux.go#L221). Its [exec init](https://github.com/opencontainers/runc/blob/d842d7719497cc3b774fd71620278ac9e17710e0/libcontainer/setns_init_linux.go#L120) also installs the stored filter. | Container setup can use mount and namespace syscalls while payloads retain the default Omnigent denials. |
| Authorization plugins return allow/deny decisions, not rewritten requests. | Moby [plugin response](https://github.com/moby/moby/blob/89c5e8fd66634b6128fc4c0e6f1236e2540e46e0/pkg/authorization/api.go#L79). [Body forwarding](https://github.com/moby/moby/blob/89c5e8fd66634b6128fc4c0e6f1236e2540e46e0/pkg/authorization/authz.go#L174) is restricted, including JSON-only content and a size limit in the request path. | An authorization plugin cannot inject the complete profile or inspect arbitrary streamed build content. |
| Rootless container setup still creates namespaces. | RootlessKit [parent setup](https://github.com/rootless-containers/rootlesskit/blob/0cc0811acc6e4daee71817383e62fb811590bc13/pkg/parent/parent.go#L175). BuildKit documents further [rootless requirements and limitations](https://github.com/moby/buildkit/blob/14d1ccb56dbc5e1748c73cda77af2a61a5c3603a/docs/rootless.md). | Removing virtualization does not remove kernel, UID mapping, seccomp, or deployment prerequisites. |


## Alternatives

| Option | Assessment |
| --- | --- |
| Dedicated microVM | Excluded by the deployment constraint. |
| Raw host Docker socket | Excluded: it grants authority outside the sandbox. A read-only socket mount does not make API operations read-only. |
| Rootless Docker in the unchanged payload sandbox | Namespace and mount denials prevent setup. Rootless alone does not inherit filesystem masks. |
| Privileged Docker-in-Docker or relaxed agent filters | Excluded: it broadens host authority or agent syscalls. |
| Shared host engine and authorization plugin | Cannot inject the complete mandatory workload profile; shared state and host-level daemon authority make mistakes more costly. |
| Private rootless engine, broker, and runtime guard | Implemented experimentally with locked host mounts, bounded state, and startup enforcement probes. |
| gVisor systrap | A possible future software isolation layer without KVM. Its rootless, builder, and compatibility behavior needs separate validation. |

A limited rollout should remain explicitly enabled on provisioned Linux runners.
Before production support, independently review the boundary, test cgroup v2
and deployment variants, validate the desired image/workflow corpus, and pin a
maintained component matrix. Missing prerequisites or unsupported policy
combinations must continue to fail without weakening ordinary agent confinement.
