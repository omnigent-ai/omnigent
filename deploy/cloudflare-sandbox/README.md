# Omnigent on Cloudflare Containers (sandbox provider)

Run each managed Omnigent host in its own
[Cloudflare Container](https://developers.cloudflare.com/containers/), inside
your own Cloudflare account. Containers start on demand, stop when idle, and
are billed for the time they run.

This directory is a **sandbox provider**, not a server deploy target. To run
the Omnigent *server* on Cloudflare, see [`../cloudflare/`](../cloudflare/).
The two are independent: this provider works with a server hosted anywhere.

Cloudflare is a **managed-host provider only**. Creating a managed session
starts a container whose entrypoint runs `omnigent host`; there is no remote
exec and no `omnigent sandbox create --provider cloudflare`.

## How it works

Cloudflare Containers are started from inside a Worker and have no Python
control-plane SDK. So the provider has two halves:

```
Omnigent server                      your Cloudflare account
┌──────────────────────┐   HTTPS    ┌─────────────────────────────────────┐
│ built-in `cloudflare`│ ─────────▶ │ controller Worker (this directory)  │
│ launcher             │   bearer   │   └─ one Durable Object per host    │
└──────────────────────┘            │        └─ one container             │
          ▲                         │             └─ `omnigent host`      │
          └──────── outbound tunnel (launch token) ───────┘               │
                                    └─────────────────────────────────────┘
```

- The launcher (`omnigent/onboarding/sandboxes/cloudflare.py`) ships with
  Omnigent and needs no extra. It calls the controller's small lifecycle API:
  reserve, start, status, keepalive, terminate.
- The controller Worker in this directory owns the containers. Each container
  is the official host image plus [`start_host.sh`](start_host.sh), which
  writes the host config, clones the repository, and runs `omnigent host`.
- The host dials **out** to the server with its launch token. Nothing connects
  in to the container.

## Prerequisites

1. A Cloudflare account on the Workers Paid plan (Containers require it).
2. Node.js and Docker on the machine you deploy from: `wrangler deploy` builds
   the image locally and pushes it to your account's registry.
3. An Omnigent server with a public HTTPS URL the containers can reach.

## Deploy the controller

```bash
cd deploy/cloudflare-sandbox
npm install
```

Set `OMNIGENT_ORIGIN` in [`wrangler.jsonc`](wrangler.jsonc) to your server's
public origin, e.g. `https://omnigent.example.com`. The controller refuses to
start a host for any other server.

Create the token the server will authenticate with, and store it as a Worker
secret (32 characters or more):

```bash
openssl rand -hex 32          # copy the output
npx wrangler secret put CONTROL_TOKEN
npx wrangler deploy
```

`wrangler deploy` prints the controller's URL, e.g.
`https://omnigent-sandbox.<your-subdomain>.workers.dev`.

## Configure the server

Keep the token in the server process environment:

```bash
export CLOUDFLARE_SANDBOX_API_TOKEN='<the CONTROL_TOKEN value>'
```

```yaml
sandbox:
  provider: cloudflare
  server_url: https://omnigent.example.com
  cloudflare:
    controller_url: https://omnigent-sandbox.<your-subdomain>.workers.dev
```

For a multi-provider server, place the same `cloudflare` block inside its
`providers:` entry.

| Key | Default | Meaning |
| --- | --- | --- |
| `controller_url` | `$CLOUDFLARE_SANDBOX_CONTROLLER_URL` | The controller Worker's URL. Required: there is no shared default. |
| `api_token_env` | `CLOUDFLARE_SANDBOX_API_TOKEN` | Server environment variable holding the controller token |
| `request_timeout_s` | `60` | Timeout for one controller request |
| `env` | none | Server environment variable NAMES to copy into each container |

### Passing credentials to the sandbox

```yaml
cloudflare:
  controller_url: https://omnigent-sandbox.<your-subdomain>.workers.dev
  env: [OPENAI_API_KEY, GIT_TOKEN]
```

The server reads each named variable from its own environment and sends the
values with the start request; the controller hands them to the container and
does not store them. Every agent in the sandbox can read them, so list only
narrowly scoped, revocable credentials. Names starting with `OMNIGENT_` are
reserved for the host launch.

## Lifecycle

| Server action | Controller call | Effect |
| --- | --- | --- |
| create a managed session | `POST /v1/sandboxes`, then `POST /v1/sandboxes/:id/start` | reserve an ID, then start the container |
| periodic keepalive while a runner works | `POST /v1/sandboxes/:id/keepalive` | push the container's idle deadline forward |
| liveness check | `GET /v1/sandboxes/:id` | report whether the container runs |
| delete the session, or the reaper sweep | `DELETE /v1/sandboxes/:id` | destroy the container |

**Idle stop.** A container stops after it has received no keepalive for
`IDLE_TIMEOUT_S` (default 900). The host's outbound tunnel does not count as
activity for Cloudflare, so the server's keepalive is what keeps a working
host up. Keep `IDLE_TIMEOUT_S` above the server's keepalive interval (600 s by
default).

Treat `IDLE_TIMEOUT_S` as a lower bound, not a deadline. In tests with a
420-second timeout, containers stopped roughly 20 to 26 minutes after the last
request. Every controller request for a sandbox, including a status read,
pushes the stop back, and `wrangler containers list` can show an instance as
live after it has stopped (or the reverse). To see whether a container runs,
read `GET /v1/sandboxes/:id`, and expect that read to extend it.

**No resume.** A container's disk does not survive a stop. When a stopped
host's session gets a new message, the server provisions a fresh sandbox; the
conversation continues, the workspace starts over (a configured repository is
cloned again). The controller never restarts a stopped sandbox under its old
ID, so an empty workspace is never passed off as the previous one.

## Sizing and limits

- `INSTANCE_TYPE` in `wrangler.jsonc` selects the
  [instance type](https://developers.cloudflare.com/containers/platform-details/limits/)
  (default `standard-2`).
- One repository per session.
- The number of running containers is the number of live hosts; your account's
  Containers limits apply.
- After `wrangler deploy`, the first start pulls the new image and can take
  about a minute.
- The image builds from `ghcr.io/omnigent-ai/omnigent-host:latest`. Pin it by
  digest in the [`Dockerfile`](Dockerfile) for a fixed rollout, and keep it at
  your server's version.

## Security notes

- Every controller endpoint, including `/healthz`, requires the bearer token.
  The API is lifecycle-only: it cannot run commands in a container.
- The controller starts hosts only for `OMNIGENT_ORIGIN`.
- The launch token, the host config and `env` values are passed to the
  container and are never written to the controller's storage.
- The container is the isolation boundary. Inside it the host, the runner and
  the agent run as one user, so the agent can read the host's environment,
  including the launch token and the `env` values. Run only agents you would
  trust with those.
- Containers have outbound internet access, like the other hosted providers.
  Restrict it with Cloudflare's
  [outbound controls](https://developers.cloudflare.com/containers/) if your
  workloads need it.

## Verify

Start the server, then confirm Cloudflare is advertised:

```bash
curl -s https://omnigent.example.com/v1/info | grep -o '"sandbox_provider[^,]*'
```

Create a managed session in the web UI or with
`POST /v1/sessions {"agent_id": "...", "host_type": "managed"}`. Its host
should come online within about a minute. Delete the session and check that
`npx wrangler containers list` shows no live instance.

For a repeatable live check, run the opt-in lifecycle tests against a
non-production server. They create one managed session without an LLM turn,
check its workspace, delete it, and separately check that the controller
releases a container it is told to terminate:

```bash
OMNIGENT_E2E_CLOUDFLARE=1 \
OMNIGENT_E2E_CLOUDFLARE_SERVER_URL=https://omnigent.example.com \
OMNIGENT_E2E_CLOUDFLARE_AGENT_ID=ag_example \
OMNIGENT_E2E_CLOUDFLARE_SERVER_TOKEN='<optional-omnigent-bearer-token>' \
CLOUDFLARE_SANDBOX_CONTROLLER_URL=https://omnigent-sandbox.<your-subdomain>.workers.dev \
CLOUDFLARE_SANDBOX_API_TOKEN='<the CONTROL_TOKEN value>' \
.venv/bin/python -m pytest tests/e2e/integrations/deploy/cloudflare/test_cloudflare_lifecycle.py -v
```

## Develop and test

```bash
npm test          # lifecycle and validation logic, no Cloudflare account needed
npx wrangler dev  # runs the Worker and its containers locally through Docker
```

For a local server, set `OMNIGENT_ORIGIN` to the URL the container reaches it
at (with Docker Desktop, `http://host.docker.internal:<port>`) and point
`controller_url` at `http://localhost:8787`. Put a `CONTROL_TOKEN=...` line in
`.dev.vars`.

## Troubleshooting

- **A working host disappears** — look for `could not keep Cloudflare sandbox`
  in the server log. The server could not push the container's idle deadline
  forward, and the message says why.
- **`CLOUDFLARE_SANDBOX_API_TOKEN` must contain the controller token** — the
  variable is not set in the server process environment.
- **HTTP 401 from the controller** — the server's token differs from the
  Worker's `CONTROL_TOKEN` secret, or the secret is shorter than 32 characters.
- **`server_url is not the server this controller is deployed for`** —
  `sandbox.server_url` and the Worker's `OMNIGENT_ORIGIN` differ.
- **The container runs but the host never comes online** — the container
  cannot reach `sandbox.server_url`, or the image is far from the server's
  version. `npx wrangler tail` shows the controller; container output is in
  the Cloudflare dashboard.
