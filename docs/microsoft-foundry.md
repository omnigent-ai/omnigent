# Microsoft Foundry

A `kind: foundry` provider runs the native Claude terminal (`omnigent claude`)
against Claude deployments in a Microsoft Foundry resource. Omnigent starts
Claude Code in its own Foundry mode (`CLAUDE_CODE_USE_FOUNDRY=1`), so Claude
Code handles the Foundry endpoint and the features that deployments hosted on
Azure don't support.

Other harnesses reject a `foundry` provider for now. Codex and the Copilot SDK
harness are tracked in
[#18198](https://github.com/omnigent-ai/omnigent/issues/18198); the OpenAI
Agents SDK harness has its own Foundry setting in
[#15080](https://github.com/omnigent-ai/omnigent/pull/15080).

## Configure

Add the provider to `~/.omnigent/config.yaml` on the host that runs the
terminal (or to `sandbox.host_config.providers` in the server config for
managed sandboxes):

```yaml
providers:
  foundry:
    kind: foundry
    resource: my-foundry          # or base_url: https://my-foundry.services.ai.azure.com
    default: [anthropic]
    anthropic:
      models:                     # Foundry deployment names
        default: claude-sonnet-5-5
        opus: claude-opus-5-5
        sonnet: claude-sonnet-5-5
        haiku: claude-haiku-5-5
```

- `resource` is the Foundry resource name only. Use `base_url` instead for a
  full endpoint, such as a private endpoint; it must be `https://`.
  Omnigent appends `/anthropic` when the URL doesn't end with it.
- `models` maps Claude's `opus`, `sonnet`, `haiku` and `fable` aliases to
  deployment names, through `ANTHROPIC_DEFAULT_<ALIAS>_MODEL`. `default` is
  the model a new session starts with. The model picker lists exactly these
  deployments, because Foundry has no model-listing API for Claude.
- Deployment names must contain `claude` (the default names, which match the
  model IDs, do), because Claude harnesses only accept Claude model IDs.

## Authenticate

**Microsoft Entra ID (default).** Leave the key out, or set `auth: entra`.
Omnigent stores no secret; Claude Code gets and refreshes tokens through the
Azure default credential chain on the host: an `az login` session, a managed
identity, or AKS workload identity. Give that identity the **Foundry User**
(formerly Azure AI User) or **Cognitive Services User** role on the resource.

Omnigent forwards the Azure identity selectors (`AZURE_CLIENT_ID`,
`AZURE_TENANT_ID`, `AZURE_FEDERATED_TOKEN_FILE`, `AZURE_AUTHORITY_HOST`,
`AZURE_CONFIG_DIR`, `IDENTITY_ENDPOINT`, `IDENTITY_HEADER`, `MSI_ENDPOINT`,
`MSI_SECRET`) from `omnigent host` to the terminal. `AZURE_CLIENT_SECRET` is
never forwarded. Any process in the terminal, including the agent's own shell
commands, can request tokens for that identity, so grant it only the role
above.

**API key.** Reference the key instead of writing it into the file:

```yaml
providers:
  foundry:
    kind: foundry
    resource: my-foundry
    auth: api_key
    api_key_ref: env:AZURE_FOUNDRY_API_KEY   # or keychain:<name>
```

Claude Code receives it as `ANTHROPIC_FOUNDRY_API_KEY`. With either method,
Omnigent unsets inherited `ANTHROPIC_FOUNDRY_AUTH_TOKEN`, Anthropic API keys
and other transport flags (`CLAUDE_CODE_USE_BEDROCK`, `_VERTEX`, `_GATEWAY`) in
the terminal, so they can't override the selected provider.
