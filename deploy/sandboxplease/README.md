# Omnigent on SandboxPlease

[SandboxPlease](https://sandboxplease.com) creates sandboxes on several
providers (E2B, Blaxel, Fly.io Sprites, Northflank, Tensorlake, onshore.sh and
others, plus Daytona and Modal with your own keys) behind one API key. The
`sandboxplease` provider runs Omnigent hosts there, from the CLI or as
server-managed hosts. This directory is **not** a server deploy target.

## Prerequisites

```bash
pip install 'omnigent[sandboxplease]'
export SANDBOXPLEASE_API_KEY=…   # https://sandboxplease.com/settings/keys
```

Set the key where the launcher runs: your shell for the CLI flow, the
**server** process for managed hosts.

## Image and routing

Sandboxes boot from `ghcr.io/omnigent-ai/omnigent-host:latest` by default.
SandboxPlease sends a public container image only to providers that can boot
one; the others are skipped. To pin a provider that cannot, build a template
with omnigent installed on that provider and name it in `template`.

`sandbox` picks where the sandbox runs: `auto` (default), a provider such as
`e2b`, or a provider and size such as `e2b/large`. Server-managed hosts can
also pass SandboxPlease routing preferences unchanged under `provider`.

## CLI-launched hosts

```bash
export OMNIGENT_SANDBOXPLEASE_SANDBOX=auto           # optional
export OMNIGENT_SANDBOXPLEASE_TEMPLATE=ghcr.io/me/omnigent-host:latest  # optional
omnigent sandbox create --provider sandboxplease
omnigent sandbox connect --provider sandboxplease --sandbox-id <id> --server https://your-host
```

## Server-managed hosts

```yaml
sandbox:
  provider: sandboxplease
  server_url: https://your-host
  sandboxplease:
    template: ghcr.io/omnigent-ai/omnigent-host:latest  # optional
    env: [OPENAI_API_KEY, GIT_TOKEN]   # server env var NAMES copied into each sandbox
    sandbox: auto                      # optional
    provider:                          # optional routing preferences
      order: [northflank]
      allow_fallbacks: true
```

The other `OMNIGENT_SANDBOXPLEASE_*` variables are the CLI equivalents:
`OMNIGENT_SANDBOXPLEASE_SANDBOX_ENV` (comma-separated names) for `env`.

## Limits

- **Fixed lifetime.** A sandbox is created with a 24 hour lifetime
  (`OMNIGENT_SANDBOXPLEASE_MAX_LIFETIME_S` overrides it) and cannot be
  extended. A managed session whose sandbox ended gets a new one on the next
  message.
- **No stop or resume.** Pausing depends on the provider SandboxPlease picks,
  so a parked managed host is relaunched instead of resumed.
- **No local port forwarding.** As with E2B, `sandbox create` skips the
  in-sandbox login and managed hosts use a server-minted token.
- **Long commands.** Each command, including the attached `omnigent host` of
  `sandbox connect`, is bound by the picked provider's maximum command
  duration. Managed hosts run detached and are not affected.
