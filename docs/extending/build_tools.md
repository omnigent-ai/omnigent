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
