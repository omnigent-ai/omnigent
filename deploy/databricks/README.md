# Deploying Omnigent on Databricks Apps

This directory deploys the Omnigent server to
[Databricks Apps](https://docs.databricks.com/aws/en/dev-tools/databricks-apps/)
via [Databricks Asset Bundles](https://docs.databricks.com/aws/en/dev-tools/bundles/):

- **Lakebase** (managed PostgreSQL) — the database for every store.
- **UC Volumes** — the artifact store for agent bundles and executor
  storage snapshots.

> **Most Databricks users want the managed offering instead.**
> [Omnigent on Databricks](https://docs.databricks.com/aws/en/omnigent/)
> (Beta) runs the server for you, wired to workspace identity,
> Foundation Models, Unity Gateway, and MLflow Tracing out of the box.
> Enable the **Omnigent** preview in your workspace settings and follow
> the quickstart there. Use this directory only when you need to
> self-manage the deployment: the managed service is not in your region
> yet, or you need control it does not expose today (custom YAML
> policies, bring-your-own provider API keys, custom egress controls).

The orchestrator at `deploy.py` builds the wheels, generates an app
`pyproject.toml` + `uv.lock`, and then runs
`databricks bundle deploy` + `bundle run` against the bundle config
in `databricks.yml`. App config (Lakebase, UC volume) lives
declaratively in `databricks.yml` — adding or removing a resource is
a YAML edit, not a Python SDK call.

Runs unchanged from a laptop. Re-runnable; every step is idempotent.

## Prerequisites

1. A Databricks workspace with Databricks Apps, Lakebase, and UC
   Volumes enabled.
2. The [Databricks CLI](https://docs.databricks.com/aws/en/dev-tools/cli/install.md)
   installed and authenticated. Either a CLI profile
   (`DATABRICKS_CONFIG_PROFILE=<profile>`) or env-based auth
   (`DATABRICKS_HOST` + `DATABRICKS_CLIENT_ID` + `DATABRICKS_CLIENT_SECRET`).
3. The repo's local venv with the `databricks` extra:
   `uv sync --extra databricks` (use `uv`, not global pip).
4. Permissions to create or use:
   - a Lakebase project (one per app — do not share with other apps);
   - a UC volume whose parent catalog/schema can grant access to the
     app service principal;
   - (optional) Databricks secrets for LLM API keys.

Set your workspace URL in `databricks.yml` under
`targets.prod.workspace.host` (it ships as a `https://example.databricks.com`
placeholder; DAB reads `workspace.host` before resolving variables, so it
must be a literal).

## One-time bootstrap

### 1. Lakebase project (one per app — never share)

Reusing a shared autoscaling project causes the migrate-on-boot hook
to fail with "permission denied for table agents" because the tables
are owned by whoever ran migrations first. Always start fresh:

```python
from databricks.sdk import WorkspaceClient
from databricks.sdk.service.postgres import Project

wc = WorkspaceClient(profile="<your-profile>")
wc.postgres.create_project(project=Project(), project_id="omnigent")

branch = "projects/omnigent/branches/production"
endpoint = f"{branch}/endpoints/primary"

import time
for _ in range(120):
    ep = wc.postgres.get_endpoint(name=endpoint)
    if ep.status and ep.status.current_state == "ACTIVE":
        break
    time.sleep(5)
else:
    raise TimeoutError(endpoint)

database = next(iter(wc.postgres.list_databases(parent=branch)))
print("database resource path:", database.name)
```

### 2. UC Volumes

```sql
CREATE SCHEMA IF NOT EXISTS main.omnigent;
CREATE VOLUME IF NOT EXISTS main.omnigent.artifacts;
```

The `artifacts` volume is referenced declaratively in `databricks.yml`
(the app resource) via `--var volume_name=…`.

### 3. First deploy — creates the app and its service principal

Run the [Deploy](#deploy) command once. The first
`databricks bundle deploy` creates the app and provisions its service
principal (SP). This first pass will **not** pass its `/health` check
yet: the SP has no Lakebase schema grants, so the migrate-on-boot hook
fails with `permission denied for schema public`. That's expected —
the next step grants those privileges.

### 4. Grant the app SP Lakebase privileges

Now that the app (and its SP) exist, grant the SP the public schema
privileges Alembic needs, then re-run the deploy:

```bash
python deploy/databricks/grant_sp_perms.py \
    --app-name omnigent \
    --lakebase-endpoint projects/omnigent/branches/production/endpoints/primary \
    --database databricks_postgres \
    --profile <your-profile>
```

> [!NOTE]
> Lakebase uses two spellings for the same database. The **resource
> path** uses a hyphenated slug — `…/databases/databricks-postgres`
> (what `deploy.py --lakebase-database` and `databricks.yml` want) —
> while the underlying **PostgreSQL database name** uses an underscore,
> `databricks_postgres` (what `grant_sp_perms.py --database` and the
> app's `PGDATABASE` use). Pass each form where shown.

After this one-time grant, re-running the deploy boots the app cleanly
and `/health` returns 200. Subsequent redeploys are a single
`deploy.py` invocation.

## Deploy

```bash
uv run python deploy/databricks/deploy.py \
    --app-name omnigent \
    --profile <your-profile> \
    --lakebase-branch projects/omnigent/branches/production \
    --lakebase-database projects/omnigent/branches/production/databases/databricks-postgres \
    --volume-name main.omnigent.artifacts
```

The script builds wheels, archives the SPA as `dist/web-ui.tar.gz`, copies the
wheels and the UI archive's parts into `src/`, regenerates `src/pyproject.toml`
and `src/uv.lock`, runs `databricks bundle deploy --target prod`, runs
`databricks bundle run omnigent --target prod`, and polls `/health`
with backoff until 200. Use repeatable `--extension-wheel` arguments to install
prebuilt Omnigent extension wheels alongside the server; `--skip-web-ui`
remains API-only.

Databricks Apps rejects any single source file over 10 MB. The SPA is
therefore shipped outside the main wheel, as one archive split into numbered
`src/web-ui.tar.gz.part-NNN` files of at most 9 MiB each; `src/app.py` joins
and extracts them at startup and points the server at the extracted directory
via `OMNIGENT_WEB_UI_DIST`. Every source file is checked against the 10 MB
limit before upload. If a Python wheel still exceeds it, reduce the Python
payload; `--skip-web-ui` does not help, since the SPA is already outside the
wheel. The UI preview ships its package as a compressed archive instead
(`.github/ui-preview/preview_bundle.py`). uv lockfiles cannot point at UC
Volume wheel paths because `uv lock` validates path sources locally.

Re-running is safe — every step is idempotent.

Override release-feature defaults using the comma-separated deploy argument:
names enable, `-name` disables, and empty uses defaults. Reload the web app
after the redeploy:

```bash
--features usage_page,harness_install
```

The Canvas page is off by default; include `canvas` in `--features` for the
apps that should show it.

See [`designs/FEATURE_FLAGS.md`](../../designs/FEATURE_FLAGS.md) for the current
inventory and rollback procedure. Runner overrides such as `-claude_osc_status`
also need to be set on separately running hosts; restart their host/runners
and launch fresh terminals.

> [!TIP]
> The generated app lock defaults to public PyPI. To use a private index or
> proxy, set `UV_INDEX_URL` before running `deploy.py`. Databricks Apps
> [supports private repositories](https://docs.databricks.com/aws/en/dev-tools/databricks-apps/dependencies#install-from-private-repositories);
> configure the matching index in the app build environment (for example,
> `UV_INDEX_URL` in `src/app.yaml`, using `valueFrom` for secret-backed values).
> The index and artifact URLs must be reachable there, with any required
> credentials provided through Databricks secrets. The local setting only
> controls lock generation; it does not configure the app's build environment.
>
> Lock generation ignores uv config files and competing index variables
> (`UV_INDEX`, `UV_DEFAULT_INDEX`, `UV_EXTRA_INDEX_URL`, `UV_FIND_LINKS`,
> `UV_CONFIG_FILE`, `UV_NO_CONFIG`) so a machine-only mirror cannot override
> the selected index. If your shell exports `UV_INDEX_URL` for local use only,
> unset it for deployment to use public PyPI. Non-index settings in config
> files are also ignored; supply TLS/timeout settings through environment
> variables such as `UV_NATIVE_TLS`, `SSL_CERT_FILE`, or `UV_HTTP_TIMEOUT`.

## Smoke check

`deploy.py` polls `/health` automatically. To check other endpoints:

```bash
TOKEN="$(databricks auth token <your-profile> --output json \
    | python -c 'import json, sys; print(json.load(sys.stdin)["access_token"])')"

curl --http1.1 -fsS \
    -H "Authorization: Bearer ${TOKEN}" \
    https://<app>.databricksapps.com/health
```

## How it works

### Authentication

The app runs as a Databricks service principal. Credentials are
managed automatically:

- **Lakebase** — OAuth tokens generated via
  `WorkspaceClient.postgres.generate_database_credential()`, injected
  into every new SQLAlchemy connection via a class-level
  `do_connect` event hook in `src/app.py`.
- **UC Volumes** — Workspace credentials used by the Databricks SDK
  (ambient in Apps).
- **TUI / API access** — Browser-based OAuth using the
  `databricks-cli` OIDC client with PKCE.

The Databricks Apps proxy injects `X-Forwarded-Email` on every
request, so the app pins `OMNIGENT_AUTH_PROVIDER=header` (see
`src/app.py`).

> [!IMPORTANT]
> Header auth trusts the `X-Forwarded-Email` header verbatim. This is
> safe **only** because the Databricks Apps platform terminates auth at
> its proxy, strips any client-supplied copy of the header, and the app
> port is never reachable except through that proxy. Don't expose the
> app process directly (e.g. a port forward or alternate ingress that
> bypasses the proxy): a caller who can set the header themselves could
> then impersonate any user. If you front the app with anything other
> than the standard Apps proxy, ensure it sanitizes the header too.

### Token lifecycle

Lakebase OAuth tokens expire after 60 minutes. The SQLAlchemy
connection pool recycles connections every 5 minutes by default
(configurable via `AP_POOL_RECYCLE_SECONDS`), ensuring fresh tokens
on new connections.

### Storage

| Component | Backend | Purpose |
|---|---|---|
| Agent specs, tasks, conversations | Lakebase (PostgreSQL) | Durable metadata |
| Agent bundles, executor snapshots | UC Volumes | Binary blob storage |
| Spaces (files and metadata) | UC Volumes (`spaces/` folder of the artifact volume) | Space files, coordinated by Lakebase advisory locks |
| DBOS workflow state | Lakebase (same DB) | Workflow recovery |
| Executor working dirs | Local ephemeral disk | Cache (restored from UC Volumes) |

Spaces keep their files in a dedicated `spaces/` folder of the artifact
volume (agent bundles are content-addressed keys, so they never collide with
it) and coordinate through transaction-scoped advisory locks on the same
Lakebase the app already uses — every app instance serving one volume root
must share that one database. This is the interim store for App deployments;
a database-backed store may replace it. With the `spaces` feature off the
store does no volume or database I/O: the routes answer 404 per request and
the store's cleanup, which reads the flag live, waits until the feature is
on. Include `spaces` in `--features` for the apps that should serve them, as
with `canvas` above.

Known limitations of the interim store: cleanup of a deleted tree runs in
bounded steps piggybacked on committed writes, so a large tree takes a while
to disappear physically after it is already gone logically (a cleanup note
the store cannot validate moves to `.trash-kept/` in the volume, bytes intact,
for an operator to inspect); each uncached
store operation costs a Files API round trip (roughly 200 ms); and a writer
can wait up to 5 s for each lock a deletion holds on its path. A rule-index rebuild retires a
fixed window of four older generations by number, so its work never grows
with the index; generations further below and pre-generation folders are not
cleaned on rebuild — lookups never read them, and the space's deletion
removes the whole index.

Measured on a deployed App, an uncached deep read pays one probe wave (about
95 ms) before its call, and a cold owner's `data.v1.list` about one call per
entry. A directory listing costs the same whatever page it asks for: the
store reads the whole directory, 1,000 entries per call and at most 50,000,
and once a directory in that space or user folder has been deleted, it
also reads one pointer per child directory and two per path segment, eight
calls at a time, repeating once if a deletion lands during the read. A
collection of 1,000 records then takes about 125 rounds of calls per listing.
The document layer's capacity probes (64 create-only slot reads per record)
make a write request take 15–40 s end to end; that cost sits above this store.

With `spaces` on, the store opens its own lazy pool of at most 16 Lakebase
connections per app instance, with no overflow, beside the app's own pool, so
R replicas hold at most 16 × R of them; the server closes it at shutdown. A record create makes about 76 short
lock statements (each file or directory operation inside it takes its locks
in a savepoint and releases them when it ends) and keeps one connection for
its whole write, about 320 Files API calls. Concurrent writes, not request
rate, set that occupancy: an instance serves up to 16 writes at once, and a
further one waits up to 15 s for a connection, then answers busy.

Writers hold their path's locks shared and deletions hold them exclusive;
each file or directory operation releases its locks when it ends, and a
record write keeps only its record lock throughout. A wait past 5 s on any
one lock answers a retryable 503 with `Retry-After: 1`; PostgreSQL times each
lock separately, so a request blocked on several path segments in turn can
wait 5 s for each. Reads take no locks: a deletion
commits by creating a generation marker, which every read consults first.
Advisory locks are not a fence: if a lock session drops mid-operation (a
database failover, say), its locks release while that operation's Files API
calls continue, so another writer or a deletion can briefly overlap it and
that operation's outcome is not guaranteed. Generation pointers are
fenced against this: a deletion commits by creating the next generation's
marker, never overwriting one, and the highest marker is live, so a deletion
whose session dropped mid-way can collide with a newer marker or add a lower
one, but never roll a directory back to an older generation. Two files are
overwritten in place and are not fenced. A rename whose session drops between
reading a space's `space.json` and overwriting it can write it back after
another replica's delete of that space committed; the space then answers a
direct lookup again but is missing from its owner's list, and its cleanup may
stop. A segment retirement whose session drops can write back an owner
index's `head.json` older than another replica's rollover, hiding that
owner's spaces in newer segments from their list. This interim store accepts
both windows; closing them needs a durable deletion record that every read
checks and a head that only moves forward. A session that fails to close is
logged.

## Configuration reference

Environment variables read by `src/app.py`:

| Variable | Source | Description |
|---|---|---|
| `PGHOST` | Databricks runtime | Lakebase hostname |
| `PGPORT` | Databricks runtime | Lakebase port (default 5432) |
| `PGDATABASE` | Databricks runtime | Lakebase database name |
| `PGUSER` | Databricks runtime | Lakebase user (service principal) |
| `PGSSLMODE` | Databricks runtime | SSL mode (default `require`) |
| `AP_LAKEBASE_ENDPOINT` | app resource `valueFrom: postgres` | Lakebase endpoint for token generation |
| `AP_ARTIFACT_VOLUME_PATH` | app resource `valueFrom: artifact_volume` | UC Volume path for artifacts |
| `DATABRICKS_APP_PORT` | Databricks runtime | App port (default 8000) |
| `AP_POOL_RECYCLE_SECONDS` | Optional | Connection pool recycle interval (default 300) |
| `OMNIGENT_CONFIG` | Optional | Path to a server config YAML. Its `sandbox:` section enables managed sandbox hosts (`host_type: "managed"`), parsed exactly as `omnigent server` parses it; a malformed section fails startup. Branding and title keys are read from the same file. |

## Multi-app safety — one bundle, many apps

The same bundle directory can deploy many apps (one per `--app-name`).
Terraform can only delete or replace what is tracked in the state it
loads, so the blast radius of a deploy is exactly that state file.

- **Remote state is per app.** `targets.<t>.workspace.root_path` ends
  in `${var.app_name}`, so `--app-name X` reads and writes state only
  under `.bundle/omnigent/X`. A deploy of X cannot mutate app Y.
- **The app resource's `name` is `${var.app_name}`.** If the loaded
  state tracks app X but you pass `app_name=Y`, terraform sees a name
  change and plans a **destroy of X + create of Y**. Never bind the
  bundle resource to one app and then deploy with a different
  `--app-name`.
- The **local** cache at `deploy/databricks/.databricks/bundle/<target>/`
  is per-*target*. Before deploying a *different* app on a target
  you've used before, drop it: `rm -rf deploy/databricks/.databricks/bundle/<target>`
  (it's only a cache; the per-app remote state is the source of truth).

If a `bundle deploy` plan ever shows a delete or replace of a
`databricks_app`, abort and re-check the bind and `--app-name` —
routine redeploys only ever update in place.

## Common deploy modes

```bash
# Iterate without rebuilding wheels (reuses dist/; useful when you only
# changed app.py / app.yaml). Skips the clean-tree check.
uv run python deploy/databricks/deploy.py --skip-build --allow-dirty ...

# API-only deploy (drops the SPA from the main wheel).
uv run python deploy/databricks/deploy.py --skip-web-ui ...

# No-OpenTelemetry deploy: runs `python app.py` instead of under
# opentelemetry-instrument, drops OTEL_TRACES_SAMPLER, and drops the platform
# telemetry_export_destinations. Use for workspaces with no OTel collector /
# UC OTel tables -- otherwise every span export fails DEADLINE_EXCEEDED to
# localhost:4317. Selects the `prod-no-otel` DAB target (same workspace/state
# as `prod`).
uv run python deploy/databricks/deploy.py --no-otel ...
```

> [!NOTE]
> `--no-otel` auto-switches the default `--target prod` to `prod-no-otel`.
> If you deploy to a custom `--target`, add the OTel-off variable overrides
> (`app_command`, `app_env`, `otel_export_destinations`) to that target too
> — see the `prod-no-otel` block in `databricks.yml` for the template. The
> deploy warns when `--no-otel` is paired with a target that lacks those
> overrides, since OTel then stays on.

## Server-managed Databricks Sandboxes

The `databricks` sandbox provider runs managed sessions (`host_type: "managed"`, or
the Web UI's New Sandbox option) in [Databricks
Sandbox](https://docs.databricks.com/aws/en/compute/serverless/sandbox) over the
workspace REST API. The Sandbox preview must be enabled in the workspace.

By default each Sandbox is created and driven by the user who started the session, with the
token they connected under **Settings → Connections → Databricks** (a Databricks
account connection). The token inside the Sandbox and its proxy bearer are that
user's, and the server's own identity is never used: a user who has not connected
is refused with a "Connect Databricks first" message and no Sandbox is created.
Code running in a Sandbox, including the agent, can read that token and act in
the workspace as its owner.

```yaml
sandbox:
  provider: databricks
  server_url: https://your-host        # public URL the Sandbox host dials back to
  databricks:
    workspace_host: https://<workspace>.cloud.databricks.com   # required
    proxy_bearer: true                 # only behind the Databricks Apps OAuth proxy
    inactivity_timeout_s: 3600         # optional idle stop; resumed on the next turn
    sandbox_id_prefix: omnigent        # optional
    image_uri: containers.example_catalog.example_schema.host_image:7  # optional
```

`workspace_host` is the workspace Sandboxes run in; a user connected to any other
workspace is refused, so their existing Sandboxes are never lost track of. With `proxy_bearer: true`,
the Sandbox's `omnigent` must include proxy-bearer support, so pin it with a
`bootstrap_command` (e.g. `uv tool install omnigent==<server version>`) if the
image's built-in copy is older than the server.

**Custom images.** `image_uri` selects a versioned Unity Catalog container image.
Bake the required Omnigent version and host dependencies into that image to avoid
installing them at every start. Omit `bootstrap_command` to run its baked
`omnigent`; an explicitly configured bootstrap command still runs on initial
launch and resume. Omitting `image_uri` keeps the default sandbox image.

**CLI bootstrap and files.** With `omnigent[databricks]` installed, run
`omnigent sandbox create --provider databricks --server https://server.example.com`
from an Omnigent checkout to build and upload its wheels through the native
sandbox Files API, then install them with the image's `uv` into a user-owned
tool environment. This requires `databricks-sdk[sandbox]>=0.159`. The CLI uses
your local Databricks SDK authentication (including `DATABRICKS_CONFIG_PROFILE`);
when the server identifies a Databricks workspace, it must match the workspace
in your local SDK configuration. The CLI refuses a mismatch rather than
redirecting your credentials to a different workspace.
`--sandbox-id <id>` attaches to an existing sandbox and resumes it if stopped.
Then run `omnigent sandbox connect --provider databricks --sandbox-id <id>
--server https://server.example.com` to start its host. `connect` also resumes
a stopped sandbox without rebuilding or reinstalling wheels.

Use `--persist-home` at creation if you need stop/resume. Some workspaces
reject stop for ephemeral storage. On images where the host config is a
symlink into temporary storage, `connect` saves just the host ID and name in
`~/.omnigent/sandbox-identity.json` so the same host reconnects after restart.
Use a unique `--host-name` for each sandbox. Files under `/tmp` do not persist.

For native downloads and HTTP/WebSocket forwarding, use the same local SDK profile:

```sh
omnigent sandbox download --provider databricks --sandbox-id "$id" /tmp/result.txt ./result.txt
omnigent sandbox forward --provider databricks --sandbox-id "$id" 8000
```

The download requires a new destination. Forwarding requires the SDK's `forward`
method (0.180 or newer) and a sandbox app listening on `0.0.0.0`. It prints a
loopback URL; use `--local-port` to choose a port and Ctrl-C to close it. This
is not a raw TCP tunnel or an interactive OAuth callback. The CLI still skips
in-sandbox browser login.

The CLI test builds real wheels and uploads them to a local simulation of the
Sandbox API. The build may access a package index. A separate shell test uses
a stand-in for `uv`. These tests do not verify live provisioning, package
installation in a sandbox, or a host connection to a running server.

**Sandbox identity and storage.** With `databricks-sdk[sandbox]>=0.177` and
workspace support, set `sandbox.databricks.persistence_enabled: true` to retain
the home directory. Set `api_scopes` in that same section to a list of scopes
the caller can grant (`--api-scope` repeated on CLI create), or `[]` for no
workspace credentials (`--no-credentials`). Omission leaves the platform
default, which can grant the owner's permissions. Identity is fixed at creation;
use a new sandbox when changing it. Do not combine `api_scopes` with legacy
`proxy_bearer`: a copied credential could grant more access than requested.

**Databricks Apps user authorization (opt-in).** For interactive sessions behind
the trusted Apps proxy only, configure user authorization for the Sandbox and
current-user APIs and any requested scopes. Enable `databricks_sandbox_obo` in
`OMNIGENT_FEATURES` and set `sandbox.databricks.apps_obo: true` with explicit
`api_scopes` and no legacy bearer. The Apps entry point verifies the delegated
user against the host owner in the app's workspace. The owner need not connect
a second account. The grant is limited to that request and its launch tasks for
at most ten minutes. No grant is stored in Connections or copied into the sandbox.
Missing consent, another user's request, an expired grant, or a disabled gate
refuses the operation. Keep the default account connection for unattended work,
including background keepalive, cleanup and scheduled runs: they have no user
request. Neither mode falls back to the app service principal.

**Apps proxy authentication is separate.** Only on images with a rotating
workspace token accepted by the Apps proxy, set `native_proxy_bearer: true`
with nonempty `api_scopes` granting the necessary access. Use an HTTPS
`server_url` you trust and matching host/runner versions. They re-read the
platform's `DEFAULT` token from `DATABRICKS_CONFIG_FILE` for that workspace
and server, without a launcher-written bearer. This does not turn a PAT into
OAuth. If the workspace only supplies a PAT that Apps rejects, keep the
connected-account setup with `proxy_bearer: true` instead of enabling OBO.

**Databricks account connection.** The server needs an account-level [custom OAuth
app integration](https://docs.databricks.com/aws/en/integrations/enable-disable-oauth)
with the redirect URL `<server_url>/v1/connections/databricks/callback` and the
scopes `all-apis offline_access` (see
[DATABRICKS_CONNECT.md](../../designs/DATABRICKS_CONNECT.md)). Set its client id and
secret in `OMNIGENT_DATABRICKS_CLIENT_ID` and `OMNIGENT_DATABRICKS_CLIENT_SECRET`,
and a credential-store key (`OMNIGENT_CREDENTIAL_KMS_KEY_ID` or
`OMNIGENT_CREDENTIAL_VAULT_KEY`) to encrypt the stored tokens. The Apps entry
point (`src/app.py`), `omnigent server`, and the Docker entry point all read these.

**Stop and resume.** A Sandbox stopped by its idle timeout is started in place on
the session's next turn, and its host is re-bootstrapped. While a runner is
connected, the keepalive runs a command in the Sandbox so it does not idle-stop,
and refreshes the proxy bearer.

**Cleanup after a user disconnects.** Teardown also acts as the owner, so if the
owner has disconnected, their Sandbox stays after the session is deleted. With
the managed-sandbox reaper enabled (`sandbox.reaper.enabled: true`; it is off by
default), each sweep retries the delete and finishes it once the owner
reconnects. Otherwise, or to remove it sooner, a workspace admin deletes it by id
(logged as `Creating Databricks Sandbox '<id>'`):
`databricks api delete /api/2.0/sandboxes/<id>`.

## Troubleshooting

| Symptom | Cause | Fix |
|---|---|---|
| Deploy refuses: "working tree has uncommitted changes" / "HEAD is not at origin/main" | Clean-tree assertion | Commit/stash, `git checkout main && git pull`, or pass `--allow-dirty` |
| `bundle deploy` fails: "Resource already managed by Terraform" | App already bound to another bundle directory | Run from that directory, or unbind: `databricks bundle deployment unbind omnigent` |
| `bundle deploy` fails: "An app with the same name already exists" | App exists but isn't bound to this bundle (or a stale per-target local cache from a *different* app made `deploy.py` skip the bind) | `rm -rf deploy/databricks/.databricks/bundle/<target>`, then bind: `databricks bundle deployment bind omnigent <app-name> --target <target> --auto-approve --var ...` |
| App fails "Error installing packages"; `/logz` shows "Ignoring existing lockfile due to … exclude newer …" then a PyPI fetch timeout | The Apps runtime pins a global uv `exclude-newer` cutoff; a lock generated without the matching option is re-resolved in-container, where PyPI is unreachable | Read the cutoff from `/logz` ("change of exclude newer timestamp from X to Y") and redeploy with `UV_EXCLUDE_NEWER=<cutoff>` in the environment |
| `permission denied for table agents` | Lakebase tables owned by wrong user | Connect as the owner and `DROP TABLE … CASCADE`; redeploy |
| `schema "dbos" already exists` | Same for the DBOS schema | `DROP SCHEMA dbos CASCADE` and redeploy |
| `permission denied for schema public` | App SP missing schema grants | Run `grant_sp_perms.py` (one-time) |
| `Field 'spec.role' cannot be empty` | Lakebase requires explicit role for extra databases | Use the project's default database; don't create extras |
| Deploy refuses because a wheel is over 10 MB | Workspace files cap at 10 MB and uv needs local wheel path sources | Reduce the wheel's Python payload; `--skip-web-ui` doesn't shrink it |
| App serves the API-only landing page | The `src/web-ui.tar.gz.part-*` files were not included, or deploy used `--skip-web-ui` | Redeploy without `--skip-web-ui` and without `--skip-build` |
| App starts cleanly but the first agent request 403s on the artifact volume | App SP has `WRITE_VOLUME` on the leaf but no `USE_CATALOG` / `USE_SCHEMA` on the parents | `deploy.py` grants both automatically — for a fresh catalog, redeploy or grant manually via `databricks grants update` |

## Files in this directory

| File | Purpose |
|---|---|
| `deploy.py` | Orchestrator. Single entry point. |
| `databricks.yml` | DAB bundle config. Declares the app + its resources. |
| `build.sh` | Cleans static, builds the web UI, builds three wheels. |
| `grant_sp_perms.py` | One-time Lakebase `public` schema grant for the app SP. |
| `src/app.py` | The app process. SQLAlchemy `do_connect` token hook + Alembic-on-boot + uvicorn. |
| `src/app.yaml` | App startup config — command + env-var wiring. |
| `src/pyproject.toml` / `src/uv.lock` | Regenerated per deploy; not committed (they pin the per-deploy wheel version). |

## See also

- [`databricks.yml`](./databricks.yml) — DAB bundle config.
- [Databricks Apps docs](https://docs.databricks.com/aws/en/dev-tools/databricks-apps/).
- [Databricks Asset Bundles docs](https://docs.databricks.com/aws/en/dev-tools/bundles/).
