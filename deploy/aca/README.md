# Omnigent on Azure Container Apps Sandboxes

[Azure Container Apps Sandboxes](https://learn.microsoft.com/azure/container-apps/sandboxes-overview)
run each sandbox as a microVM in a *sandbox group* in your own Azure
subscription. The `aca` provider uses them for **server-managed hosts**: the
server creates a sandbox when a session is created with
`"host_type": "managed"`, starts `omnigent host` in it, and deletes it when the
session is deleted.

What shapes this provider:

- **Your subscription, your identity.** The server authenticates with
  `DefaultAzureCredential`, normally a managed identity holding the
  **Container Apps SandboxGroup Data Owner** role on one sandbox group.
  Omnigent never creates Azure resources; you create the group once (below).
- **Disk images.** Sandboxes boot from a disk image imported from a container
  image. By default the server imports the official
  `ghcr.io/omnigent-ai/omnigent-host:latest` on first launch and reuses it.
- **Suspend and resume.** An idle sandbox is suspended to a memory snapshot and
  resumed under the same id on the next message, with its workspace intact.
  `stop_on_archive: true` suspends a session's sandbox when it is archived.
- **Managed launch only.** `omnigent sandbox create --provider aca` is not
  supported yet.
- **No GPUs.** Sandboxes have none.

## Prerequisites

```bash
pip install 'omnigent[aca]'   # adds azure-identity
```

The server needs network access to
`https://management.<region>.azuredevcompute.io`, and its public URL
(`sandbox.server_url`) must be reachable from the sandboxes.

## Create the sandbox group

Create the group, a user-assigned identity for the Omnigent server, and the role
assignment with the Azure CLI. ARM template deployments of
`Microsoft.App/sandboxGroups` currently fail preflight validation, so the group
is created with a direct request:

```bash
SUB=$(az account show --query id -o tsv)
az group create -n omnigent-sandboxes -l westus3
GROUP_ID=/subscriptions/$SUB/resourceGroups/omnigent-sandboxes/providers/Microsoft.App/sandboxGroups/omnigent
az rest --method put --url "https://management.azure.com$GROUP_ID?api-version=2026-07-01" \
  --body '{"location": "westus3"}'
az identity create -g omnigent-sandboxes -n omnigent-server
az role assignment create --scope "$GROUP_ID" \
  --role "Container Apps SandboxGroup Data Owner" \
  --assignee-object-id "$(az identity show -g omnigent-sandboxes -n omnigent-server --query principalId -o tsv)" \
  --assignee-principal-type ServicePrincipal
az identity show -g omnigent-sandboxes -n omnigent-server --query clientId -o tsv
```

Attach `omnigent-server` to the Omnigent server (for example, the Container App
that runs it) and set its client id as `sandbox.aca.identity_client_id`. A new
role assignment can take a few minutes to apply; until then, calls fail with
HTTP 403.

For a server on your own machine, Microsoft's
[`aca` CLI](https://sandboxes.azure.com/docs/sandboxes/quickstart/setup-cli)
is shorter: `aca sandboxgroup create --name omnigent --location westus3 -g
omnigent-sandboxes` creates the group and grants your signed-in user the Data
Owner role, and `DefaultAzureCredential` then uses your `az login`. Leave
`identity_client_id` unset in that case.

## Server config

The provider is behind the `aca_sandboxes` release feature, which is off by
default. Turn it on with `OMNIGENT_FEATURES=aca_sandboxes` on the server (see
[release feature flags](../../designs/FEATURE_FLAGS.md)). The server reads it
before each launch, resume, command and keepalive. While it is off, the server
makes no new Azure calls for ACA: launches and resumes are refused with a message
naming the flag, and keepalive refreshes stop. Stopping, inspecting and deleting
sandboxes still work, so archived and deleted sessions are cleaned up.

```yaml
sandbox:
  provider: aca
  server_url: https://omnigent.example.com
  stop_on_archive: true        # optional: suspend archived sessions' sandboxes
  aca:
    subscription_id: 00000000-0000-0000-0000-000000000000
    resource_group: omnigent-sandboxes
    sandbox_group: omnigent
    region: westus3
    identity_client_id: 11111111-1111-1111-1111-111111111111
    env: [ANTHROPIC_API_KEY]   # server env var NAMES copied into each sandbox
```

Every key is optional in YAML and falls back to an environment variable on the
server, so a deployment can keep the block out of its config file:

| Key | Env fallback | Default |
| --- | --- | --- |
| `subscription_id` | `OMNIGENT_ACA_SUBSCRIPTION_ID` | required |
| `resource_group` | `OMNIGENT_ACA_RESOURCE_GROUP` | required |
| `sandbox_group` | `OMNIGENT_ACA_SANDBOX_GROUP` | required |
| `region` | `OMNIGENT_ACA_REGION` | required unless `endpoint` is set |
| `endpoint` | `OMNIGENT_ACA_ENDPOINT` | `https://management.<region>.azuredevcompute.io` |
| `identity_client_id` | `OMNIGENT_ACA_IDENTITY_CLIENT_ID` | `DefaultAzureCredential`'s own choice |
| `token_scope` | `OMNIGENT_ACA_TOKEN_SCOPE` | `https://dynamicsessions.io/.default` |
| `image` | `OMNIGENT_ACA_HOST_IMAGE` | `ghcr.io/omnigent-ai/omnigent-host:latest` |
| `disk_image_id` | `OMNIGENT_ACA_DISK_IMAGE_ID` | imported from `image` |
| `image_pull_identity` | — | anonymous pull |
| `cpu_millicores` / `memory_mib` / `disk_gib` | — | `2000` / `4096` / `40` |
| `auto_suspend_s` | — | `1800` |
| `env` | `OMNIGENT_ACA_SANDBOX_ENV` (comma-separated) | none |
| `egress_policy` | — | unrestricted egress |
| `vnet_connection` | — | none |

`token_scope` exists because the preview SDK and the published REST spec name
different scopes. Change it only if token requests are refused.

### Disk images

On the first launch the server imports `image` into the sandbox group and labels
the disk image with a hash of the reference; later launches reuse it. The import
runs once and can take several minutes. The server remembers the image it
resolved, so a later launch reads that one image instead of listing the group.
The search reads at most 5 pages (500 images); past that the launch fails and
asks for `disk_image_id`. To import ahead of time, or to pick up a
newer build of a moving tag such as `:latest`, delete the old disk image or set
`disk_image_id` to one you imported yourself. For a private registry, set
`image_pull_identity` to `system` or a user-assigned identity's client id that
can pull from it.

### Idle suspend and keepalive

ACA counts executions and inbound traffic as activity, but not the host's
outbound tunnel. While an agent is working, the server runs a trivial command in
the sandbox on every keepalive tick (every 600 s by default): one
`executeShellCommand` call per live sandbox per tick, with a cached token.
`auto_suspend_s` must be at least twice that interval; the launch fails
otherwise. After the session goes idle the sandbox suspends, and the next
message resumes it. The resumed sandbox's old host is stopped and a new one
starts with a fresh launch token.

### Model credentials and egress

`env` copies server environment variables into the sandbox at creation. ACA
returns a sandbox's environment to anyone who can read the sandbox, so prefer an
egress policy that injects credentials at the network layer. `egress_policy` is
passed to ACA unchanged; see the ACA egress documentation for its schema. For
example, this policy denies other egress and adds a managed-identity token to
requests for an Azure AI Foundry endpoint:

```yaml
    egress_policy:
      defaultAction: Deny
      rules:
        - name: foundry
          match: {host: my-foundry.services.ai.azure.com, scheme: https}
          action:
            type: Transform
            headers:
              - operation: Set
                name: Authorization
                valueRef:
                  managedIdentityRef:
                    resource: https://cognitiveservices.azure.com
                    format: "Bearer {value}"
```

Pointing a harness at that endpoint is separate harness configuration
(`sandbox.host_config`).

## Verify

With the server running, run the end-to-end driver from the root of a checkout.
It reads the sandbox group with the `OMNIGENT_ACA_*` settings and your Azure
login. Set `OMNIGENT_E2E_TOKEN` to a login token when the server requires
sign-in:

```bash
python -m tests.e2e.integrations.deploy.aca.e2e_managed --server https://omnigent.example.com
```

It checks that a launched sandbox registers, answers a turn, survives a suspend
and resume with its workspace, and is deleted with the session.

## Troubleshooting

- **HTTP 401 or 403**: the identity lacks the Data Owner role on this group,
  the role assignment has not applied yet, or `token_scope` is wrong.
- **Launch times out after the sandbox is Running**: the sandbox cannot reach
  `server_url`. Check `egress_policy` and the VNet connection.
- **Disk image import failed**: the error from ACA is in the server log. Check
  the image reference and `image_pull_identity`.
