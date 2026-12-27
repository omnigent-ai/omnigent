# Omnigent on Daytona

[Daytona](https://www.daytona.io) sandboxes give you disposable cloud
machines for running Omnigent hosts, two ways:

- **CLI-launched**: `omnigent sandbox create` / `connect` provisions a
  sandbox from your terminal, ships your local checkout into it, and
  registers it as a host with your server.
- **Server-managed**: the server provisions a sandbox automatically
  when a session is created with `"host_type": "managed"` and
  terminates it when the session is deleted.

Sandboxes boot from the official prebaked host image, so startup is
seconds once Daytona has cached the image as an internal snapshot —
the very first launch from a given image takes a few minutes while
Daytona pulls and snapshots it.

## Prerequisites

```bash
pip install 'omnigent[daytona]'   # installs the daytona SDK extra
```

Omnigent uses the v0 namespace of Daytona SDK 2.x, which connects only to
Daytona Cloud. For a self-hosted Daytona, use Omnigent 0.25, the last release
on Daytona SDK 0.x, which honors `DAYTONA_API_URL`:

```bash
pip install 'omnigent[daytona]>=0.25,<0.26'
```

> [!IMPORTANT]
> **Egress on Daytona is allowlisted, which shapes how you run hosts
> (CLI-launched and managed alike).** Daytona
> [Tier 1/2 organizations](https://www.daytona.io/docs/en/limits/)
> permit outbound traffic only to a
> [fixed allowlist](https://www.daytona.io/docs/en/network-limits) of
> public domains (git hosts, package managers, the major AI provider
> APIs) that org admins **cannot modify**. Two consequences:
>
> 1. The in-sandbox host's dial-back to your Omnigent `server_url` is
>    blocked unless that URL is on the allowlist — otherwise the
>    launch times out with "managed host did not come online".
> 2. The agent's LLM calls only work against an **allowlisted model
>    endpoint** (`api.openai.com`, `api.anthropic.com`, …). A private
>    or gateway endpoint is blocked the same way.
>
> **Two ways to satisfy this:**
>
> - **Tier 3+** (a $500 *usage top-up* — prepaid sandbox credit, not a
>   fee) lifts the egress restriction entirely: point `server_url` at
>   your real server and use any model endpoint.
> - **On Tier 1/2, contact [Daytona support](mailto:support@daytona.io)**
>   with the hosts your sandboxes must reach (your `server_url`, plus
>   any model endpoint that is not on the allowlist). Daytona can lift
>   the restriction for legitimate use.

Create an API key in the [Daytona dashboard](https://app.daytona.io)
(Dashboard → Keys) and make it available where the launcher runs —
your shell for the CLI flow, the **server** process for managed
sandboxes:

```bash
export DAYTONA_API_KEY=dtn_…
# Optional: a target region
# export DAYTONA_TARGET=us
# export DAYTONA_OUTBOUND_PROXY_URL=https://user:pass@proxy.example.com:28431
```

## CLI-launched sandboxes

Provision a sandbox and ship your local checkout into it:

```bash
omnigent sandbox create --provider daytona --server https://omnigent.example.com
```

This pulls the host image, builds wheels from your local checkout, and
overlays them on top — so the sandbox runs *your* code, not whatever
the image was built from. Then register it as a host with your server:

```bash
omnigent sandbox connect --provider daytona \
  --sandbox-id <id-printed-by-create> \
  --server https://omnigent.example.com
```

`connect` runs `omnigent host` inside the sandbox (over a PTY session)
and holds the connection open in your terminal — Ctrl-C tears it down.
New sessions targeting that host now run in the sandbox.

Running multiple sandboxes against one server? Pass a unique
`--host-name <label>` to each `connect` — the server keys hosts on
(owner, name), and sandboxes that share a hostname collide.

Sandboxes are disposable. When your code changes, create a new one —
and delete the old one (Daytona sandboxes have no lifetime cap, and
the CLI flow disables idle auto-stop, so abandoned sandboxes keep
billing until removed via the
[dashboard](https://app.daytona.io) or `daytona-v0 delete <id>`).

> [!NOTE]
> On Tier 1/2 organizations the `--server` URL must pass the egress
> allowlist or the in-sandbox `omnigent host` can't dial back — see
> the [tier note](#prerequisites) above.

To inject LLM/git credentials into a CLI-launched sandbox, set
`OMNIGENT_DAYTONA_SANDBOX_ENV` in your shell to a comma-separated list
of variable names (e.g. `ANTHROPIC_API_KEY,GIT_TOKEN`) before running
`create` — the named variables are copied from your environment into
the sandbox at provision time.

## Server-managed sandboxes

Add a `sandbox:` section to the server config (`omnigent server -c
config.yaml`, or `<data_dir>/config.yaml`):

```yaml
sandbox:
  provider: daytona
  server_url: https://your-host    # public URL sandboxes dial back to
```

`server_url` must be reachable *from Daytona's cloud* — a public HTTPS
URL, not `localhost`. Sessions created with `host_type: "managed"`
(the API call or the Web UI's New Sandbox option) then run on a fresh
Daytona sandbox; the create returns immediately and provisioning
happens in the background, exactly like the [Modal managed
flow](../modal/README.md#server-managed-sandboxes) — including
repository workspaces and the first-message rendezvous. Daytona resumes
stopped or archived managed sandboxes in place. If a sandbox was deleted,
Omnigent creates a replacement with a fresh workspace.

Optional `daytona:` settings:

```yaml
sandbox:
  provider: daytona
  server_url: https://your-host
  daytona:
    image: docker.io/<you>/omnigent-host:latest  # default: official image
    env: [OPENAI_API_KEY, ANTHROPIC_API_KEY, GIT_TOKEN]
    cpu: 4                   # vCPUs; default: 2
    memory: 8                # GiB; default: 4
    disk: 20                 # GiB; default: Daytona's own
    auto_stop_minutes: 60    # idle minutes; default: never auto-stop
    auto_delete_interval: 60 # minutes; default: never auto-delete
    secrets: {MY_API_KEY: my-secret-name}
```

Create `my-secret-name` in your Daytona organization first, using the
[Daytona dashboard](https://app.daytona.io), the SDK, or the API. Omnigent
only references it by name. Daytona sets `MY_API_KEY` to an opaque
placeholder, and its egress proxy substitutes the real value only in HTTPS
request headers (such as `Authorization` or `X-Api-Key`) sent to hosts on
the secret's allowlist, or to any host if the secret has no allowlist. It
does not substitute in request bodies, query strings, or plain HTTP.
Only requests sent through that proxy are substituted, so Omnigent adds the
`HTTP_PROXY`/`HTTPS_PROXY`/`NO_PROXY` variables and Daytona's CA bundle
variables to `OMNIGENT_RUNNER_ENV_PASSTHROUGH` in sandboxes that mount
secrets. This lets harnesses such as OpenCode verify the proxy's TLS
certificate when calling an allowed host. Use
`env` for values the sandbox must read directly and `secrets` for
credentials that must never be readable as plaintext there. As with
`env`, the in-sandbox host forwards the standard credential variables
(`ANTHROPIC_API_KEY`, `OPENAI_API_KEY`, `GIT_TOKEN`, …) to its runners,
and `OMNIGENT_RUNNER_ENV_PASSTHROUGH` must name any other variable, such
as `MY_API_KEY` (see
[Credentials](#credentials-for-the-sandbox-llm-keys-git-tokens)).

The default 2 vCPU / 4 GiB fits a host driving one interactive
session. A workspace that builds and tests inside the sandbox needs
more: at 4 GiB a real monorepo suite does not OOM-kill, it silently
starves — the cgroup hits its memory ceiling continuously, containers
the tests start cannot get memory, and specs fail with no `oom_kill`
to point at.

`auto_stop_minutes` lets Daytona stop a sandbox that has been idle for
that many minutes; the next message resumes it in place with its
workspace. The server pushes the idle timer back every 10 minutes
(`OMNIGENT_MANAGED_KEEPALIVE_INTERVAL_S`) while the agent works and until
the runner's idle timeout runs out (`runner.idle_timeout_s` in
`sandbox.host_config`, one hour by default), so the value must be at
least twice that interval: 20 minutes by default. New sandboxes use the
configured value. Existing sandboxes keep their timer unless a slower
keepalive cadence raises that minimum above an existing positive timer.
The next keepalive then extends it to the new minimum. Setting
`auto_stop_minutes` to `0` or leaving it unset disables idle auto-stop
on running sandboxes at their next keepalive.

`auto_delete_interval` makes Daytona delete a sandbox that has stayed
stopped for that many minutes (`0` deletes on stop). It does not stop a
running sandbox or clean it up after a failed delete request.

With `sandbox.stop_on_archive: true` or `auto_stop_minutes`, stopped
sandboxes can expire too. Resuming after expiry creates a fresh workspace,
losing uncommitted changes. Sizing and auto-delete settings apply only to new
sandboxes; resumed sandboxes keep the settings they were created with.

A top-level `sandbox.host_config:` (provider-agnostic) holds verbatim
in-sandbox `~/.omnigent/config.yaml` content — e.g. a `providers:`
block routing a harness through a self-hosted gateway — installed into
the sandbox before `omnigent host` starts. The block is server-managed:
entries injected by a previous launch are replaced or removed on the
next launch/resume, while config created inside the sandbox survives.
Keep secrets out via
`api_key_ref: env:VAR` (resolved in the sandbox against the injected
env). See the [sandbox-runners config
table](../kubernetes/overlays/sandbox-runners/README.md#configuration-sandbox-configyaml)
for the shape.

### Launch from a registered snapshot

To skip the image build on the first managed launch, register a snapshot in the
Daytona organization and region used by the server. Set `HOST_SHA` to the short
commit hash from a published Omnigent host image tag.

```sh
daytona-v0 snapshot create "omnigent-host-${HOST_SHA}" \
  --image "ghcr.io/omnigent-ai/omnigent-host:sha-${HOST_SHA}" \
  --cpu 2 --memory 4 --disk 10
```

Set `sandbox.daytona.snapshot` to the registered name in your server config,
for example `snapshot: omnigent-host-a1b2c3d`. The snapshot supplies the image
and resources, so omit `image`, `cpu`, `memory`, and `disk` from the Daytona
block. When upgrading, register a new snapshot from the new image tag and
update the configured name for future launches. Daytona deactivates a snapshot
after two weeks without use. By default Omnigent creates directly from the
snapshot; if it is inactive, reactivate it in Daytona before retrying. To
enable automatic reactivation, add `daytona_snapshot_reactivation` to the
server's `OMNIGENT_FEATURES` and grant its API key `write:snapshots`.
Omnigent then checks once per launch and polls at most once per second while
waiting. Activation and sandbox creation share a 15-minute budget.

## Credentials for the sandbox (LLM keys, git tokens)

For credentials the sandbox must read directly, `sandbox.daytona.env`
lists the **names** of variables to copy from the
**server's own environment** into every sandbox at provision time.
Values never live in the config file — set them where the server runs:

```bash
export OPENAI_API_KEY=sk-…       # on the server
export GIT_TOKEN=github_pat_…    # private-repo clone/fetch/push
```

```yaml
sandbox:
  provider: daytona
  server_url: https://your-host
  daytona:
    env: [OPENAI_API_KEY, GIT_TOKEN]
```

A listed name that is **not** set in the server's environment fails the
launch loudly (it would otherwise surface much later as an opaque
harness auth failure inside the sandbox).

For credentials that only travel in HTTPS request headers,
[`sandbox.daytona.secrets`](#server-managed-sandboxes) keeps the
plaintext out of the sandbox instead.

Which variables to inject — providers, gateways, subscriptions, git —
is identical to Modal; see the [variable table and per-plan
recipes](../modal/README.md#llm-credentials-for-managed-sandboxes) and
[git credentials](../modal/README.md#git-credentials-private-repositories).
The in-sandbox host forwards the same standard set to its runners, and
`OMNIGENT_RUNNER_ENV_PASSTHROUGH` (as an injected variable) names any
extras. With `DAYTONA_OUTBOUND_PROXY_URL` set, runners inherit the sandbox's
proxy and CA variables. `HTTP_PROXY` and `HTTPS_PROXY` point to Daytona's gateway,
which connects to the upstream proxy using the credentials in the configured URL.

The same env-injection also carries **credentials for connecting to
the server itself**, for a host that authenticates its dial-back with
user credentials instead of a launch token. Managed launches never
need this: the server injects a per-launch host token automatically.
But a [CLI-launched](#cli-launched-sandboxes) host does when the
server requires authentication — inject the keys for the relevant
server, e.g. `DATABRICKS_HOST` + `DATABRICKS_TOKEN` (or
`DATABRICKS_CLIENT_ID` / `DATABRICKS_CLIENT_SECRET`) for a
Databricks-fronted server, by naming them in
`OMNIGENT_DAYTONA_SANDBOX_ENV` before `create` — and the in-sandbox
host mints fresh bearer tokens from them on every reconnect. See
[Connecting to an authenticated
server](../modal/README.md#connecting-to-an-authenticated-server) in
the Modal guide.

> [!NOTE]
> On **Tier 1/2**, the agent's model endpoint must also be on the
> allowlist (`api.openai.com`, `api.anthropic.com`, …). A private or
> gateway endpoint set as `OPENAI_BASE_URL` / `ANTHROPIC_BASE_URL` is
> blocked; see the [tier note](#prerequisites) for the options.

## Security considerations

- **Plaintext env values live in Daytona's control plane.** Values from
  `sandbox.daytona.env` are sent to Daytona's API as literal sandbox env
  vars and stored in sandbox metadata. Use `sandbox.daytona.secrets` for
  credentials that only need to go in HTTPS headers to allowed hosts,
  and give each such secret a host allowlist in Daytona: a secret
  without one is substituted for any host, so code in the sandbox could
  send its value to a host it controls.
  When you need plaintext env values, prefer **scoped, short-lived**
  credentials: a fine-grained PAT limited to the repos a session needs,
  or a gateway token over a root provider key.
- **All managed sandboxes share one Daytona org + API key.**
  Cross-user isolation between Omnigent users rides entirely on
  Daytona's sandbox boundaries, and the shared org key can enumerate
  and delete any user's sandbox. Same single-tenant-org shape as the
  Modal provider; scope the org to this workload and nothing else.
- **The host token's default validity window is 7 days.** Connected hosts
  renew the same token halfway through that window, extending the validity
  of any leaked copy too. Disconnected tokens expire after the last renewal
  plus that window; a relaunch mints a fresh token. Admins can override the
  window with [`sandbox.token_ttl_s`](../README.md#run-hosts-in-cloud-sandboxes).

## Troubleshooting

- **"managed host did not come online within 120s"** — on Tier 1/2
  organizations this is almost always the egress firewall blocking the
  host's dial-back to `server_url` (see the tier note above). Verify
  with `curl <server_url>/health` inside a sandbox. On Tier 3+, check
  `/tmp/omnigent-host.log` inside the sandbox.
- **Slow first launch** — the initial create from a new image builds a
  Daytona snapshot (minutes); subsequent launches are seconds.
- **"Organization is suspended: Please verify your email address"** —
  complete email verification in the
  [dashboard](https://app.daytona.io/dashboard/limits) (signing up via
  GitHub/Google SSO arrives pre-verified).

## Lifecycle notes

- **No platform lifetime cap.** Unlike Modal's 24-hour limit, Daytona
  sandboxes run until deleted. Omnigent disables Daytona's 15-minute
  idle auto-stop at provision time (a session host must survive gaps
  between turns) unless [`auto_stop_minutes`](#server-managed-sandboxes)
  sets a longer one, and deletes the sandbox when its session is deleted.
- **First launch per image is slow.** Daytona builds an internal
  snapshot from the image on first use (minutes for the ~1.4 GiB host
  image); subsequent launches reuse it (seconds).
- **Custom images** work like Modal's: build the `host` target of
  [`deploy/docker/Dockerfile`](../docker/Dockerfile)
  (`--platform linux/amd64`) and push it to any registry Daytona can
  pull from, then set `sandbox.daytona.image` or
  `OMNIGENT_DAYTONA_HOST_IMAGE`.

## Environment variable reference

| Variable | Where it's read | Purpose |
|---|---|---|
| `DAYTONA_API_KEY` | CLI machine / server | Daytona API credentials (required) |
| `DAYTONA_API_URL` | CLI machine / server | Not supported: a value other than `https://app.daytona.io/api` stops the launch. For a self-hosted Daytona, use Omnigent 0.25 |
| `DAYTONA_TARGET` | CLI machine / server | Target region for new sandboxes |
| `DAYTONA_OUTBOUND_PROXY_URL` | CLI machine / server | Upstream HTTP(S) proxy for new sandboxes and their runners. The URL may embed credentials. Resumed sandboxes keep their original proxy |
| `OMNIGENT_DAYTONA_HOST_IMAGE` | CLI machine / server | Override the host image ref (`sandbox.daytona.image` takes precedence) |
| `OMNIGENT_DAYTONA_SANDBOX_ENV` | CLI machine / server | Comma-separated launcher-side env var names to inject (`sandbox.daytona.env` takes precedence for managed) |
