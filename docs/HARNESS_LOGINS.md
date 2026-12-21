# Per-user harness logins (operator guide)

On a shared server, each user connects their own enterprise harness
logins (Codex, Claude Code, Antigravity, GitHub Copilot) once in
**Settings → Harnesses**. Logins are stored encrypted per user in the
credential store (KMS or Vault Transit), refreshed server-side, and
vended access-token-only to server-launched sessions (managed sandbox,
shared host, remote runner).
Own-host local logins are untouched. The feature is behind the
default-off `harness_logins` flag.

## 1. Configure providers and enterprise allowlists

Subscription providers in the deployment config declare which harnesses
users may connect and which enterprise tenants are accepted. A set
allowlist fails closed: personal accounts are rejected at connect,
refresh, and vend.

```yaml
providers:
  codex-enterprise:
    kind: subscription
    cli: codex
    default: openai
    allowed_workspace_ids: ["<chatgpt-workspace-id>"]
  claude-enterprise:
    kind: subscription
    cli: claude
    default: anthropic
    allowed_organization_ids: ["<claude-org-uuid>"]
  antigravity-enterprise:
    kind: subscription
    cli: antigravity
    default: gemini
    allowed_domains: ["example.com"]
  copilot-enterprise:
    kind: subscription
    cli: copilot
    allowed_organizations: ["example-org"]
```

The credential store needs an encryption key
(`OMNIGENT_CREDENTIAL_KMS_KEY_ID` or `OMNIGENT_CREDENTIAL_VAULT_KEY`
with `VAULT_ADDR` / `VAULT_TOKEN`).

Harness-login blobs routinely exceed 4 KB. On KMS, storing one needs
envelope encryption: enable the `kms_envelope_writes` feature (after
the reader-first rollout in `designs/FEATURE_FLAGS.md`) and grant the
server `kms:GenerateDataKey` on the credential key; without it,
connecting a large login is rejected with an explanatory error. Vault
Transit has no 4 KB limit, so a Vault deployment needs no extra flag
or permission for large logins.

With only this configured, users connect by pasting credentials
manually in Settings → Harnesses.

## 2. Enable one-click sign-in (login broker)

The login broker runs the vendor OAuth flows server-side so users just
click **Sign in with …**: device-code flows for Codex and Copilot
(enter a short code on the vendor page, nothing pasted back), and
paste-code flows for Claude Code and Antigravity (sign in on the vendor
page, paste the authorization code back). It runs as a
privilege-separated worker with no database credentials, no KMS decrypt
rights, and no server secrets; vendor CLIs run pinned and
checksum-verified in an isolated HOME with egress only to vendor auth
hosts.

Enable it in the server environment:

```sh
OMNIGENT_HARNESS_LOGIN_BROKER=1
# Pin the vendor CLIs the broker may run (path + checksum). A harness
# whose pin is missing, not executable, or fails checksum verification
# is not offered for one-click sign-in.
OMNIGENT_HARNESS_LOGIN_BROKER_CLIS='{
  "claude":      {"path": "/opt/clis/claude", "sha256": "<hex>"},
  "codex":       {"path": "/opt/clis/codex",  "sha256": "<hex>"},
  "antigravity": {"path": "/opt/clis/agy",    "sha512": "<hex>"}
}'
# Copilot needs no CLI: set your GitHub App client id for the device
# flow (falls back to OMNIGENT_GITHUB_APP_CLIENT_ID).
OMNIGENT_COPILOT_GITHUB_CLIENT_ID="<github-app-client-id>"
# Optional: bwrap (default on Linux) or none (dev / non-Linux).
OMNIGENT_HARNESS_LOGIN_BROKER_ISOLATION=bwrap
# Optional: chain egress through a corporate proxy (no direct egress).
# The vendor-host allowlist still applies.
OMNIGENT_HARNESS_LOGIN_BROKER_UPSTREAM_PROXY="http://user:pass@proxy.example.com:3128"
```

Restart the server after changing these. Settings → Harnesses then
shows **Sign in with …** as the primary action for each harness the
broker can run; manual paste stays available under "Paste credentials
manually". Harnesses the broker cannot run keep the manual fields and
show a hint that one-click sign-in is not configured.

The broker also performs server-side token refresh by re-running the
official CLIs, so enabling it is what keeps connections alive without
relogin prompts.
