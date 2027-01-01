# Omnigent on Daytona

[Daytona](https://www.daytona.io) sandboxes give you disposable cloud
machines for running Omnigent hosts, two ways:

- **CLI-launched**: `omnigent sandbox create` / `connect` provisions a
  sandbox from your terminal, ships your local checkout into it, and
  registers it as a host with your server.
- **Server-managed**: the server provisions a sandbox automatically
  when a session is created with `"host_type": "managed"` and
  terminates it when the session is deleted.

Omnigent runs on the Daytona v2 platform. Sandboxes boot from the official
prebaked host image, which Omnigent registers as a Daytona image the first
time it is used. That first launch waits about a minute for the import;
later launches reuse the image and start in seconds.

## Prerequisites

```bash
pip install 'omnigent[daytona]'   # installs the daytona SDK extra
```

The provider needs Daytona SDK 2.20 or later. From 6 January 2027 Daytona
[queues sandbox starts](https://www.daytona.com/docs/lifecycle#capacity-queue)
while it has no free capacity, and 2.20 is the
[first version that handles queued starts](https://www.daytona.com/changelog/capacity-waits-mac-reservation-terms-and-tls-passthrough-domains).

Omnigent uses the Daytona SDK's v2 client, which connects to Daytona Cloud.
To stay on Daytona v0, pin Omnigent 0.27, the last release on Daytona v0. For
a self-hosted Daytona, use Omnigent 0.25, the last release on Daytona SDK
0.x, which honors `DAYTONA_API_URL`:

```bash
pip install 'omnigent[daytona]>=0.27,<0.28'   # Daytona v0
pip install 'omnigent[daytona]>=0.25,<0.26'   # self-hosted Daytona
```

Create an API key in the [Daytona dashboard](https://app.daytona.com/dashboard/keys)
and make it available where the launcher runs — your shell for the CLI
flow, the **server** process for managed sandboxes. A key synced from
Daytona v0 works on v2 unchanged. The key needs `write:sandboxes`,
`delete:sandboxes` (to delete sandboxes, including through
`auto_delete_interval`) and `write:images` (to register the host image), plus
`read:secrets` when you attach [secrets](#server-managed-sandboxes).

```bash
export DAYTONA_API_KEY=dtn_…
# Optional: a region ID such as us, eu or us-east
# export DAYTONA_TARGET=eu
# Optional: an outbound proxy (see Credentials below)
# export DAYTONA_OUTBOUND_PROXY_URL=https://proxy.example.com:3128
# export DAYTONA_OUTBOUND_PROXY_CREDENTIALS_SECRET=PROXY_CREDENTIALS
```

Daytona v2 sandboxes have open egress by default, so the in-sandbox host
can reach any public `server_url` and model endpoint.

## Upgrading from Daytona v0

Omnigent 0.27 and earlier ran on Daytona v0. Later releases run on
Daytona v2 only, and Omnigent can't reach sandboxes it created on v0:

- A managed session recorded on a v0 sandbox gets a fresh v2 sandbox on
  its next message. The new workspace starts empty, so uncommitted changes
  in the v0 sandbox are not carried over.
- The v0 sandbox keeps running, and billing, until you delete it.

Before you upgrade:

1. Finish or archive the managed sessions you still need, and push any
   work you want to keep from their sandboxes.
2. Delete their v0 sandboxes from the [v0 dashboard](https://app.daytona.io)
   or with `daytona-v0 delete <id>`. Omnigent labels each one
   `omnigent-name`.
3. Create the secrets you reference in `sandbox.daytona.secrets` again as
   Daytona v2 project secrets (see [below](#server-managed-sandboxes)).
   v2 secret names use only letters, digits and underscores.
4. Move outbound proxy credentials out of `DAYTONA_OUTBOUND_PROXY_URL` into
   a project secret (see [Credentials](#credentials-for-the-sandbox-llm-keys-git-tokens)).

Upgrade every server replica at once. A server on one platform can't find
sandboxes created on the other, so while old and new replicas run side by
side, each replaces the other's sandboxes with fresh ones, and the replaced
sandboxes keep billing. The same happens if you roll back to 0.27: sessions
get fresh v0 sandboxes, so delete the v2 sandboxes labelled `omnigent-name`
from the [dashboard](https://app.daytona.com) or with
`daytona sandbox delete <id>`.

Daytona syncs v0 API keys, registries and snapshots into the
organization's default project; a v0 snapshot becomes an image with the
same name, so `sandbox.daytona.snapshot` keeps working there. Daytona can
also import an archived v0 sandbox as a new v2 sandbox (see
[Migrate from Daytona v0](https://www.daytona.com/docs/migrate-from-v0)),
but Omnigent does not reattach an imported sandbox to its session.

## CLI-launched sandboxes

Provision a sandbox and ship your local checkout into it:

```bash
omnigent sandbox create --provider daytona --server https://omnigent.example.com
```

This registers the host image, builds wheels from your local checkout,
and overlays them on top — so the sandbox runs *your* code, not whatever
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

A CLI-launched sandbox stops 24 hours after `create` or the last
`connect`, the longest lifetime Daytona's base plan allows. It keeps its
disk: the next `connect` starts it again and gives it another 24 hours.
Sandboxes are disposable. When your code changes, create a new one and
delete the old one from the [dashboard](https://app.daytona.com) or with
`daytona sandbox delete <id>`; a stopped sandbox still bills for its disk.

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
repository workspaces and the first-message rendezvous. Daytona starts
stopped managed sandboxes in place. If a sandbox was deleted, Omnigent
creates a replacement with a fresh workspace.

Optional `daytona:` settings:

```yaml
sandbox:
  provider: daytona
  server_url: https://your-host
  daytona:
    image: docker.io/<you>/omnigent-host:v0.27.0  # default: official image
    env: [OPENAI_API_KEY, ANTHROPIC_API_KEY, GIT_TOKEN]
    cpu: 4                   # CPU cores; default: 2
    memory: 8                # GiB; default: 4
    disk: 20                 # GiB; default: Daytona's own
    auto_stop_minutes: 60    # default: 24 hours
    auto_delete_interval: 60 # minutes; default: never auto-delete
    secrets: {MY_API_KEY: MY_API_KEY}
```

`secrets` maps a sandbox env var name to a Daytona project secret. Create the
secret first, using the
[dashboard](https://app.daytona.com/dashboard/secrets), the SDK, the API, or
the CLI, with the domains it may be sent to:

```bash
printf %s 'secret-value' | daytona secret set MY_API_KEY --stdin \
  --allowed-domain api.example.com
```

Omnigent only references the secret by name. Daytona sets `MY_API_KEY` to an
opaque placeholder, and its egress proxy substitutes the real value in HTTPS
requests (request line, headers and the first 1 MiB of the body) sent to the
secret's allowed domains. Plain HTTP and other hosts get the placeholder.
Once a secret is attached, all of the sandbox's traffic on ports 80 and 443
passes through that proxy, which speaks HTTP/1.1 only and terminates TLS with
its own certificate authority. Clients that pin certificates, or require
HTTP/2 or HTTP/3, fail in such a sandbox. Omnigent adds Daytona's CA bundle
variables to `OMNIGENT_RUNNER_ENV_PASSTHROUGH` in sandboxes that mount
secrets, so harnesses such as OpenCode that filter their environment still
verify the proxy's certificate. Use
`env` for values the sandbox must read directly and `secrets` for
credentials that must never be readable as plaintext there. As with
`env`, the in-sandbox host forwards the standard credential variables
(`ANTHROPIC_API_KEY`, `OPENAI_API_KEY`, `GIT_TOKEN`, …) to its runners,
and `OMNIGENT_RUNNER_ENV_PASSTHROUGH` must name any other variable, such
as `MY_API_KEY` (see
[Credentials](#credentials-for-the-sandbox-llm-keys-git-tokens)).

The default 2 cores / 4 GiB fits a host driving one interactive
session. A workspace that builds and tests inside the sandbox needs
more: at 4 GiB a real monorepo suite does not OOM-kill, it silently
starves — the cgroup hits its memory ceiling continuously, containers
the tests start cannot get memory, and specs fail with no `oom_kill`
to point at.

Every Daytona v2 sandbox has a lifetime timer that can't be disabled.
Omnigent creates persistent sandboxes that stop, keeping their disk,
when it fires: `auto_stop_minutes` after the last keepalive, or 24 hours
when it is unset (the longest the base plan allows; it can't exceed your
plan's session length). The next message starts a stopped sandbox in place
with its workspace. The server pushes the timer back every 10 minutes
(`OMNIGENT_MANAGED_KEEPALIVE_INTERVAL_S`) while the agent works and until
the runner's idle timeout runs out (`runner.idle_timeout_s` in
`sandbox.host_config`, one hour by default), so the value must be at
least twice that interval: 20 minutes by default.

`auto_delete_interval` makes Daytona delete a sandbox that has stayed
stopped for that many minutes (`0` deletes it when it stops). Omnigent
sets it as Daytona's idle-delete action, timed from the last keepalive
or other activity; a stopped sandbox has no activity. It needs an API
key with `delete:sandboxes`.

With `sandbox.stop_on_archive: true`, `auto_stop_minutes` or the default
24-hour timer, stopped sandboxes can expire through `auto_delete_interval`.
Resuming after expiry creates a fresh workspace, losing uncommitted changes.
Sizing, lifecycle and proxy settings apply only to new sandboxes; resumed
sandboxes keep the settings they were created with.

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

### Launch from a registered image

By default Omnigent registers the configured registry image itself, under a
name derived from the reference. To manage the image yourself instead,
register it in the Daytona project and region the server uses. Set
`HOST_SHA` to the short commit hash from a published Omnigent host image tag.

```sh
daytona image create "omnigent-host-${HOST_SHA}" \
  --ref "ghcr.io/omnigent-ai/omnigent-host:sha-${HOST_SHA}"
```

Set `sandbox.daytona.snapshot` to the registered name in your server config,
for example `snapshot: omnigent-host-a1b2c3d`, and omit `image`. `cpu`,
`memory` and `disk` still apply. When upgrading, register a new image from the
new tag and update the configured name for future launches. Daytona v2 images
never go inactive.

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

For credentials that only travel in HTTPS requests,
[`sandbox.daytona.secrets`](#server-managed-sandboxes) keeps the
plaintext out of the sandbox instead.

Which variables to inject — providers, gateways, subscriptions, git —
is identical to Modal; see the [variable table and per-plan
recipes](../modal/README.md#llm-credentials-for-managed-sandboxes) and
[git credentials](../modal/README.md#git-credentials-private-repositories).
The in-sandbox host forwards the same standard set to its runners, and
`OMNIGENT_RUNNER_ENV_PASSTHROUGH` (as an injected variable) names any
extras.

To send sandbox web traffic through a forward proxy your organization runs,
set `DAYTONA_OUTBOUND_PROXY_URL` on the server. Daytona v2 refuses
credentials in the URL. If the proxy needs them, store `username:password`
in a project secret whose allowed domains include the proxy host (`["*"]`
when the host is an IP address), use an `https` proxy URL, and set
`DAYTONA_OUTBOUND_PROXY_CREDENTIALS_SECRET` to the secret's name:

```bash
printf %s 'proxy-user:proxy-password' | daytona secret set PROXY_CREDENTIALS \
  --stdin --allowed-domain proxy.example.com
export DAYTONA_OUTBOUND_PROXY_URL=https://proxy.example.com:3128
export DAYTONA_OUTBOUND_PROXY_CREDENTIALS_SECRET=PROXY_CREDENTIALS
```

The proxy must be publicly reachable: Daytona refuses proxy addresses in
private or reserved ranges, so an internal-only proxy does not work. Daytona
routes the sandbox's traffic on ports 80 and 443 through the proxy
transparently. For other ports, it sets `HTTP_PROXY` and `HTTPS_PROXY` in the
sandbox to its own egress endpoint, never to your proxy, and Omnigent passes
those variables and Daytona's CA variables through to runners. The proxy
credentials never enter the sandbox.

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

## Security considerations

- **Plaintext env values live in Daytona's control plane.** Values from
  `sandbox.daytona.env` are sent to Daytona's API as literal sandbox env
  vars and stored in sandbox metadata. Use `sandbox.daytona.secrets` for
  credentials that only need to go in HTTPS requests to known hosts,
  and keep each secret's allowed domains narrow: a secret allowed for
  `*` is substituted for any host, so code in the sandbox could send its
  value to a host it controls.
  When you need plaintext env values, prefer **scoped, short-lived**
  credentials: a fine-grained PAT limited to the repos a session needs,
  or a gateway token over a root provider key.
- **All managed sandboxes share one Daytona project + API key.**
  Cross-user isolation between Omnigent users rides entirely on
  Daytona's sandbox boundaries, and the shared key can enumerate
  and delete any user's sandbox. Same single-tenant shape as the
  Modal provider; scope the project to this workload and nothing else.
- **The host token's default validity window is 7 days.** Connected hosts
  renew the same token halfway through that window, extending the validity
  of any leaked copy too. Disconnected tokens expire after the last renewal
  plus that window; a relaunch mints a fresh token. Admins can override the
  window with [`sandbox.token_ttl_s`](../README.md#run-hosts-in-cloud-sandboxes).

## Troubleshooting

- **"managed host did not come online within 120s"** — check that
  `server_url` is reachable from the internet (its `/health` endpoint
  should answer from inside a sandbox), then read `/tmp/omnigent-host.log`
  inside the sandbox.
- **Slow first launch** — the first launch from a new image waits for
  Daytona to import it (about a minute for the host image); later
  launches take seconds.
- **"Daytona sandbox creation failed: … forbidden"** — the API key lacks a
  permission listed under [Prerequisites](#prerequisites), such as
  `delete:sandboxes` for `auto_delete_interval` or `write:images` for
  registering the host image.
- **"`DAYTONA_OUTBOUND_PROXY_URL` embeds credentials"** — move them into a
  project secret; see [Credentials](#credentials-for-the-sandbox-llm-keys-git-tokens).

## Lifecycle notes

- **Lifetime timer.** Daytona stops a sandbox `auto_stop_minutes` (24
  hours by default) after its last keepalive and keeps its disk, which
  still bills while stopped. Omnigent deletes a managed sandbox when its
  session is deleted.
- **Waiting for capacity.** While Daytona has no free capacity, Omnigent
  waits up to 15 minutes for a new sandbox (image import included) or a
  stopped one. Daytona queues the start of a stopped sandbox for up to 10
  minutes; a second wake follows that start and doesn't extend its time in
  the queue. If Daytona accepted the start late, the wake waits up to 15 more
  minutes, until the start has left the queue. The launch or wake then fails
  and says so. A new sandbox that did not start is deleted; a stopped one
  keeps its files, and the next message or `connect` tries again.
- **First launch per image is slow.** Omnigent imports each image
  reference once per project and region (about a minute for the ~4 GB host
  image); later launches reuse it (seconds). A moving tag such as `:latest`
  stays at the content first imported until you delete the registered
  image (`daytona image delete <name>`), so prefer version tags.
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
| `DAYTONA_TARGET` | CLI machine / server | Region ID for new sandboxes and registered images, e.g. `us` or `eu` |
| `DAYTONA_OUTBOUND_PROXY_URL` | CLI machine / server | Forward proxy for new sandboxes' web traffic, without credentials. Resumed sandboxes keep their original proxy |
| `DAYTONA_OUTBOUND_PROXY_CREDENTIALS_SECRET` | CLI machine / server | Name of the project secret holding the proxy's `username:password`. Needs an `https` proxy URL |
| `OMNIGENT_DAYTONA_HOST_IMAGE` | CLI machine / server | Override the host image ref (`sandbox.daytona.image` takes precedence) |
| `OMNIGENT_DAYTONA_SANDBOX_ENV` | CLI machine / server | Comma-separated launcher-side env var names to inject (`sandbox.daytona.env` takes precedence for managed) |
