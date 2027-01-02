# Agent YAML spec

Omnigent can run an agent from a single YAML file:

```bash
omnigent run path/to/agent.yaml
```

Use this file to choose the harness/model, write the agent-owned system
instructions, and declare which tools, sub-agents, OS access, and policies the
agent can use.

## Minimal agent

```yaml
name: hello_agent
prompt: |
  You are a concise assistant. Answer directly and ask a follow-up question when
  the request is ambiguous.

executor:
  harness: claude-sdk
  model: databricks-claude-sonnet-4-6
  auth:
    type: databricks
    profile: oss
```

`prompt` may also be replaced by `instructions: AGENTS.md`; relative paths are
resolved from the YAML file's directory.

These fields define the portable, agent-authored portion of the system prompt.
Omnigent may append framework-owned lifecycle or metadata instructions at
runtime after agent and per-request instructions; those additions are not part
of the agent YAML.

## Common top-level fields

| Field | Required? | Purpose |
| --- | --- | --- |
| `name` | Recommended | Stable identifier shown in sessions and logs. |
| `prompt` | Usually | Inline agent-owned system instructions. |
| `instructions` | Optional | Inline instructions or a path to an instructions file. If set, it takes precedence over `prompt`. |
| `executor` | Recommended | Harness, model, and auth settings. |
| `tools` | Optional | MCP tools, Python function tools, sub-agents, handoffs, or inherited tools. |
| `policies` | Optional | Guardrails that inspect requests, responses, tool calls, or tool results. |
| `params` | Optional | Typed user parameters available to tools/skills. |
| `os_env` | Optional | Enables local OS tools such as file reads, writes, edits, and shell commands. |
| `terminals` | Optional | Named interactive terminal environments the agent can launch. |
| `async` | Optional | Whether async work tools are exposed. Defaults to `true`. |
| `cancellable` | Optional | Whether the session can be cancelled. Defaults to `true`. |
| `timers` | Optional | Whether timer tools are exposed. Defaults to `true`; set `false` to turn them off. |
| `tool_groups` | Optional | Opt out of framework-owned tool groups the agent cannot use. Every group defaults to `true`. |

## Executor

```yaml
executor:
  harness: claude-sdk        # see the harness id list below
  model: databricks-claude-opus-4-7
  reasoning_effort: high     # optional spec default: low | medium | high | xhigh (harness-dependent)
  auth:
    type: databricks
    profile: oss             # Databricks profile for model routing
```

Canonical `executor.harness` ids:

| Family | Headless / SDK | Native TUI |
|---|---|---|
| Claude Code | `claude-sdk` | `claude-native` |
| Codex | `codex` | `codex-native` |
| Cursor | `cursor` | `cursor-native` |
| OpenCode | — | `opencode-native` |
| Goose | `goose` | `goose-native` |
| Kiro | — | `kiro-native` |
| Antigravity | `antigravity` | `antigravity-native` |
| GitHub Copilot | `copilot` | — |
| Devin | — | `devin-native` |
| Qwen Code | `qwen` | `qwen-native` |
| Kimi Code | `kimi` | `kimi-native` |
| Hermes | `hermes` | `hermes-native` |
| Pi | `pi` | `pi-native` |
| Grok Build | `grok` | — |
| Jcode | `jcode` | — |
| OpenAI | `openai-agents`, `open-responses` | — |
| Custom ACP agent | `acp:<slug>` | — |

Aliases such as `claude`, `opencode`, `devin`, `agy`, `github-copilot`,
`kimi-code`, `qwen-code`, `grok-build` and `native-goose` resolve to these ids.

Set the Databricks profile under `executor.auth`. The older top-level
`executor.profile` shorthand is legacy and should not be used in new specs.

`executor.reasoning_effort` sets the agent's default reasoning effort. It applies
to the main session and to every sub-agent dispatch that doesn't pass its own
per-dispatch effort, and is validated against the harness's effort vocabulary at
launch. The older `llm.reasoning_effort` is still accepted as a back-compat alias
(lifted to `executor.reasoning_effort` at parse time); when both are set,
`executor.reasoning_effort` takes precedence.

### OpenAI-compatible gateways and cost

`harness: openai-agents` reaches any OpenAI-compatible gateway (LiteLLM,
OpenRouter, vLLM, …) through `auth: {type: api_key, api_key: …, base_url: …}` or
a key/gateway provider in `~/.omnigent/config.yaml`. Omnigent prices a turn from
the cost the gateway reports for each reply — a `usage.cost` annotation on the
completed response, or an `x-litellm-response-cost` header — before falling back
to the provider's `pricing:` block or the model catalog, so gateway model aliases
the catalog does not know still show a Session cost. A LiteLLM gateway reports an
exact cost for streamed replies only when its
`litellm_settings.include_cost_in_streaming_usage` is enabled; Omnigent reads
that annotation on the Responses API path, while chat-completions turns use the
header when available.

The `cursor` harness (Cursor's `cursor-agent`) is the exception: it talks
only to Cursor's own backend and has no custom API base-URL, so the Databricks
gateway / `auth.type: databricks` does not apply. Authenticate it with
`CURSOR_API_KEY` (or a prior `cursor-agent login`), optionally pinned via
`auth: {type: api_key, api_key: ${CURSOR_API_KEY}}`, and choose a Cursor model
id (e.g. `auto`, `gpt-5`) rather than a `databricks-*` id.

The `kiro-native` harness is the native Kiro CLI terminal path used by
`omnigent kiro`. It requires `kiro-cli` on `PATH` and Kiro's own login/auth; it
does not use Databricks, OpenAI, or Anthropic provider credentials. Plain
`harness: kiro` is not a generic Omnigent harness id. Kiro's TUI remains the
authoritative approval surface; supported one-time tool approvals can also be
mirrored into Chat cards, while persistent trust choices remain explicit Kiro
TUI/flag actions. See `kiro-native-elicitation.md`.

### Antigravity (Gemini)

`harness: antigravity` runs the agent through Google's
[Antigravity SDK](https://pypi.org/project/google-antigravity/)
(`pip install "omnigent[antigravity]"`). It defaults to **Gemini 3.5 Flash**
and can also drive Claude / GPT-OSS. Authenticate with an Antigravity /
Gemini API key, or Vertex AI (`project` / `location`) — the SDK is
Gemini-native and has no OpenAI-compatible gateway / Databricks path.

For the native `omni agy` CLI, use the separate
[native agy gateway guide](native-agy-gateways.md), which covers native Gemini
gateways and Databricks profiles configured through `omni setup`.

```yaml
executor:
  harness: antigravity         # aliases: agy, google-antigravity (native: antigravity-native, agy-native)
  model: gemini-3.5-flash
  auth:
    type: api_key
    api_key: ${GEMINI_API_KEY}     # or ANTIGRAVITY_API_KEY
```

The native `antigravity-native` harness (aliases `agy-native`,
`native-antigravity`) launches the signed-in `agy` CLI instead and passes a
session or dispatch `model` straight to `agy --model`, so it accepts any id the
CLI's `agy models` catalog lists — Gemini as well as the Claude / GPT ids the
account's separate quota offers. For `sys_session_send` dispatch overrides,
Omnigent rejects only Databricks-served ids (`system.ai.`, `databricks-` or
`databricks/` prefixes) for it, and never rewrites an agy id to a Databricks
spelling, even when a Databricks provider is the default. A Databricks profile
configured for native agy (`native_gemini: true`) serves only Gemini models,
under agy's names, not Claude / GPT ids.

### Codex tool switches

With `harness: codex`, `web_search: false` turns off Codex's built-in web
search and `disable_native_tools: true` turns off its native shell tools, so
shell commands use Omnigent tools and policies. For a directory bundle using
`config.yaml`, place them in `executor.config`:

```yaml
spec_version: 1
name: codex-worker
executor:
  type: omnigent
  config:
    harness: codex
    web_search: false
    disable_native_tools: true
```

The switches accept YAML booleans; omitting either switch or setting it to YAML
`null` leaves it unset and preserves operator restrictions. Boolean settings
apply on every Codex route, including ChatGPT login, API-key providers and brokered
gateways. They only restrict tools: `web_search: true` and
`disable_native_tools: false` do not re-enable tools that the runner's operator
turned off. Locked profiles still require `web_search: false` and
`disable_native_tools: true`, and `broker_gateway` rejects `null`.

Upgrade runners before relying on these restrictions on ordinary routes. Older
runners ignore the spec's tool switches on those routes.

### Pi context files

With `harness: pi` or `pi-native`, Pi automatically appends context files such
as `AGENTS.md` and `CLAUDE.md` from the workspace, its ancestors, and Pi's global
agent directory. Regular `pi` also loads context from the agent bundle's root.
To disable this discovery for an agent, set `context_files: false`:

```yaml
name: focused-agent
executor:
  harness: pi
  context_files: false
prompt: |
  Follow these explicit agent instructions.
```

For a directory bundle using `config.yaml`, place the option in `executor.config`:

```yaml
spec_version: 1
name: focused-agent
executor:
  type: omnigent
  config:
    harness: pi
    context_files: false
instructions: AGENTS.md
```

The default is `true`; the value must be a YAML boolean. Explicit `prompt:` or
`instructions:` content (including an explicitly referenced `AGENTS.md`) and
Omnigent's runtime instructions are still sent to Pi. This option maps to Pi's
`--no-context-files` flag. It does not disable skills, extensions, or Pi's
separate `SYSTEM.md` discovery. It supports `pi` and `pi-native` only.

### Pi bundle resources

A `harness: pi` directory bundle can ship Pi's own project-local resources, and
sessions load them even though Pi runs in the session workspace rather than in
the bundle:

- `.pi/extensions/<name>/` directories (or top-level `.pi/extensions/*.ts` /
  `*.js` files) are passed to Pi with `--extension`; `package.json`
  `pi.extensions` entries must be files inside the extension directory.
  Extensions run as code inside the Pi process, so bundle only extensions you
  trust. Hook-style extensions (for example `before_agent_start`) take full
  effect; tools an extension registers are loaded but not offered to the model,
  because sessions expose only Omnigent's bridged tools to Pi.
- `skills/<name>/SKILL.md` and `.pi/skills/<name>/SKILL.md` are passed with
  `--skill` and follow the `skills` filter; when both roots define the same
  name, `skills/` wins.
- A bundle-root `AGENTS.override.md`, `AGENTS.md` or `CLAUDE.md` (Pi's order) is
  appended to the agent's instructions as an automatic context file. It is not
  appended twice when the spec already adopted that same file as its
  `instructions:`, and `context_files: false` disables it; an `AGENTS.md` the
  spec already adopted as the agent's instructions is unaffected by that option.

Under an `os_env` sandbox, Pi is granted read-only access to the `skills/`,
`.pi/skills/` and `.pi/extensions/` directories it is passed, so bundled
resources load from inside the sandbox too; the bundle root itself is not
exposed.

### Pi system prompt

With `harness: pi` or `pi-native`, `system_prompt_mode` controls how Omnigent
sends agent instructions to Pi:

- `append` (default) keeps Pi's base prompt and appends agent instructions
  using `--append-system-prompt`. The base is Pi's built-in coding prompt or a
  discovered `SYSTEM.md`.
- `replace` sends agent instructions as the base using `--system-prompt`.
  Pi's built-in coding prompt and discovered `SYSTEM.md` are omitted. An explicit
  empty `--append-system-prompt` also prevents discovery of `APPEND_SYSTEM.md`.

For native Pi in append mode, authored instructions are added after the normally
selected `APPEND_SYSTEM.md`: the trusted workspace's `.pi/APPEND_SYSTEM.md`, or
the active Pi agent directory's file as a fallback. `--no-approve` / `-na`
exclude the project file. If the Pi version cannot be detected, project selection
requires an explicit `--approve` / `-a`; stored or interactive trust is not inferred.
Explicit native `--append-system-prompt` arguments
select append inputs themselves and disable this automatic selection, matching
Pi's CLI behavior. `context_files: false` does not disable `APPEND_SYSTEM.md`;
use replacement mode or explicit append arguments to exclude it.
Regular Pi SDK sessions use explicit composed instructions rather than
automatically loading `APPEND_SYSTEM.md`.

To replace the base prompt and disable workspace context discovery:

```yaml
name: support-agent
executor:
  harness: pi
  system_prompt_mode: replace
  context_files: false
prompt: |
  You are a customer-support assistant.
```

For a directory bundle, set `executor.config.system_prompt_mode`:

```yaml
spec_version: 1
name: support-agent
executor:
  type: omnigent
  config:
    harness: pi
    system_prompt_mode: replace
    context_files: false
instructions: AGENTS.md
```

Regular `pi` delivers composed agent/request/runtime instructions. Native Pi
loads the spec's resolved authored instructions at terminal launch; replacement
requires non-empty authored instructions, checked at spec load. Per-turn runtime
delivery is unchanged.
Both modes preserve explicit agent instructions. Replacement removes Pi's default
tool summaries and coding guidelines; tool schemas and execution still work.
`context_files` is independent and still defaults to `true`. Skills, the working
directory footer, and extension hooks remain active; extensions can modify the
final prompt. This setting supports `pi` and `pi-native` only. Native settings
apply on the next terminal launch; explicit native CLI arguments remain available.

### GitHub Copilot

`harness: copilot` runs the agent through the
[Microsoft Copilot SDK](https://pypi.org/project/microsoft-copilot-sdk/)
(`pip install "omnigent[copilot]"`). Unlike SDK 1.x (`github-copilot-sdk`), the
SDK 2.x wheel does not bundle the Copilot runtime binary. Instead, the SDK
downloads and caches the matching native Copilot runtime (~220 MB) on first use
(under `~/.cache/copilot-sdk/cli/` on Linux, `~/Library/Caches/copilot-sdk/cli/`
on macOS, or `%LOCALAPPDATA%\copilot-sdk\cli\` on Windows), and Omnigent spawns
it out-of-process over stdio. No separate CLI install is needed on hosts with
network access to GitHub Releases.

Upgrading from SDK 1.x: `github-copilot-sdk` and `microsoft-copilot-sdk` both
install the `copilot` package. `uv sync` removes the old distribution
automatically. With manual `pip` or `uv pip` installs, uninstall
`github-copilot-sdk` first, then reinstall the `copilot` extra. Setup reports
mixed installations as not installed. Removing the old distribution after
installing the new one deletes shared `copilot` files, so reinstall the extra
after removing the old distribution.

For pre-warmed or offline environments:

- Pre-provision the runtime bundle (~220 MB) after installing the extra with
  `python -m copilot download-runtime`.
- Set `COPILOT_CLI_PATH` to point to an explicit extracted SDK 2 runtime binary
  (not an old standalone interactive Copilot CLI binary). On Windows, point
  `COPILOT_CLI_PATH` at `copilot-runtime.exe` with `runtime.node` kept alongside
  it in the same directory.
- Set `COPILOT_SKIP_CLI_DOWNLOAD=1` to disable automatic runtime downloads.
- Set `COPILOT_CLI_EXTRACT_DIR` to override the version-specific cache
  directory.
- When running under the `omnigent host` daemon, the runner strips ambient
  environment variables by default. Operators who rely on `COPILOT_CLI_PATH`,
  `COPILOT_SKIP_CLI_DOWNLOAD`, `COPILOT_CLI_EXTRACT_DIR`,
  `COPILOT_CLI_DOWNLOAD_BASE_URL`, or proxy variables (`HTTPS_PROXY`,
  `HTTP_PROXY`, `NO_PROXY`) must forward the exact variable names via
  `OMNIGENT_RUNNER_ENV_PASSTHROUGH` (comma-separated).

By default, Copilot authenticates against GitHub's Copilot backend with a
**GitHub token** that carries Copilot access: a fine-grained PAT with the
"Copilot Requests" permission, or an OAuth token from the GitHub CLI
(`gh auth token`) / Copilot CLI. Resolution: spec `auth.api_key`, then a token
registered via `omnigent setup` (the `copilot:` config block), then ambient
`COPILOT_GITHUB_TOKEN` / `GH_TOKEN` / `GITHUB_TOKEN`. Choose a Copilot model id
(e.g. `claude-haiku-4.5`, `gpt-5-mini`, or `auto`) when using GitHub's backend.
Omitting the model uses the runtime's configured default. Classic `ghp_` PATs
are not accepted by Copilot.

Copilot also supports routing through the Databricks Unity Gateway via SDK 2's
BYOK provider mode (configured via `omnigent setup` or
`auth: {type: databricks, profile: ...}`), using a Databricks serving endpoint
model id (`databricks-*`) and no GitHub token.

The runtime may auto-approve read-only native commands without calling the SDK
permission handler. Omnigent can only review the permission requests it receives.

```yaml
executor:
  harness: copilot             # alias: github-copilot
  model: claude-haiku-4.5      # a Copilot model id (or databricks-* with Databricks gateway)
  auth:
    type: api_key
    api_key: ${GH_TOKEN}       # a GitHub token with Copilot access
```

To route through a LiteLLM proxy, OpenRouter or another Anthropic- or
OpenAI-compatible endpoint, declare a `key`, `gateway` or `local` provider in
`~/.omnigent/config.yaml` and reference it (`auth: {type: provider, name: …}`),
or set `copilot: {backend: provider, provider: <name>}` to make it Copilot's
default. Copilot then uses the SDK's bring-your-own-key mode: no GitHub token is
used, the model id is the provider's own (a Claude model uses the provider's
`anthropic` family and others `openai`; a provider with only one of the two
serves every model through it), and the provider's `wire_api` selects Chat
Completions or Responses. For Databricks, use `auth: {type: databricks, profile: …}`.

### Kimi Code

`harness: kimi` runs the agent through Moonshot AI's
[Kimi Code CLI](https://github.com/MoonshotAI/Kimi-Code) headlessly via
`kimi --print --output-format stream-json` per turn. Install the binary
with `curl -fsSL https://code.kimi.com/kimi-code/install.sh | bash`
and authenticate once with `kimi login` (OAuth or a Moonshot API key).

```yaml
executor:
  harness: kimi               # alias: kimi-code
  model: kimi-k2-turbo
```

By default Kimi authenticates against Moonshot AI's backend — Omnigent
declares no `executor.auth` block. To route through a gateway, either set
`HARNESS_KIMI_GATEWAY_BASE_URL` + `HARNESS_KIMI_GATEWAY_API_KEY` in the
shell, declare a key/gateway provider in `~/.omnigent/config.yaml`, or use
`executor.auth: {type: databricks, profile: …}` and let Omnigent resolve
the workspace.

Tool-call policies on Kimi turns need Kimi Code 2.6.0 or newer. With that version,
a turn that has policies to apply runs through `kimi acp` instead of
`kimi -p`, so each native tool call (shell, file read and edit, web fetch) goes
through the TOOL_CALL policy and approval cards before it runs. On those turns:

- Sub-agent tools (`Agent`, `AgentSwarm`) are not available.
- User-level MCP servers and Kimi hooks are not loaded; the turn starts from a
  private Kimi home that keeps only the model and provider settings.
- Skills come from `HARNESS_KIMI_SKILLS_DIRS`, not from the user's Kimi home.
- `HARNESS_KIMI_CONTINUE_LAST` is ignored.

On Kimi older than 2.6.0, or when the installed version cannot be read, a turn with
policies to apply runs `kimi -p` without them and logs one warning per session. Setting
`KIMI_UNSUPPORTED_POLICY_MODE` to `"refuse"` in `omnigent/inner/kimi_executor.py`
fails those turns instead.

CLI flags such as `--harness` and `--model` can override or supply missing
executor values for a run. Databricks credentials come from the spec's
`executor.auth` block or your `omnigent setup` provider config — there is
no profile flag.

### OpenCode

`harness: opencode-native` runs the real OpenCode TUI against a private
`opencode serve` per conversation, the same path `omnigent opencode` uses. It
requires OpenCode 2.0.x (`npm i -g @opencode/cli@2.0.32`). Free models need no
sign-in; run `opencode auth login` to add your own providers. Omnigent stores no
OpenCode credential. See the [OpenCode harness guide](opencode-native.md).

```yaml
executor:
  harness: opencode-native     # aliases: opencode, native-opencode
  model: anthropic/<model-id>  # optional; OpenCode's provider/model form
  variant: max                 # optional; same as a model#max suffix, and wins over one
```

### Goose

`harness: goose` runs Block's [Goose](https://github.com/block/goose) headlessly
over ACP (`goose acp`). Goose's mid-turn tool approvals surface as web
elicitation cards. `harness: goose-native` is the terminal-first counterpart
that `omnigent goose` launches; there, Goose's own TUI approval is the tool
gate. Both require the `goose` CLI 1.38 or newer (`brew install block-goose-cli`)
configured with a provider via `goose configure`; Omnigent stores no Goose
credential.

```yaml
executor:
  harness: goose               # native: goose-native (alias: native-goose)
  model: <model-id>            # optional; forwarded as GOOSE_MODEL
```

The provider stays whatever `goose configure` selected unless
`HARNESS_GOOSE_PROVIDER` overrides it.

### Devin

`harness: devin-native` wraps the Devin CLI TUI (Cognition), the same path
`omnigent devin` uses. Install it with
`curl -fsSL https://cli.devin.ai/install.sh | bash` and sign in with
`devin auth login`; Omnigent stores no Devin credential. The removed
`devin-acp` id still resolves here. See the
[Devin harness guide](devin-native.md).

```yaml
executor:
  harness: devin-native        # aliases: devin, devin-acp, native-devin
```

### Hermes

`harness: hermes` runs the Hermes Agent CLI (Nous Research) via
`hermes chat -q` per turn, resuming Hermes' own session store between turns. `harness: hermes-native` is the terminal-first path
`omnigent hermes` uses. Install Hermes 0.17.0 or newer with
`curl -fsSL https://hermes-agent.nousresearch.com/install.sh | bash` and pick a
provider with `hermes model`; Omnigent stores no Hermes credential.

```yaml
executor:
  harness: hermes              # native: hermes-native (alias: native-hermes)
  model: <provider>/<model-id> # optional; omit for Hermes' configured default
```

### Grok Build and Jcode

`harness: grok` (alias `grok-build`) and `harness: jcode` are builtin ACP CLI
harnesses: Omnigent drives `grok agent stdio` or `jcode acp` through the same
generic ACP wrap as `acp:<slug>`. By default each CLI owns its auth and model
selection (`grok login --device-auth`, or a provider in `~/.jcode/config.toml`),
so a `model` override is refused. When Omnigent's inference config binds
`jcode` to an OpenAI-compatible Chat Completions provider, Omnigent writes a
session-private Jcode config instead and forwards `model`. Jcode is not offered
Omnigent's MCP tools. See the README's *Grok Build and Jcode* section for install
steps.

```yaml
executor:
  harness: grok                # or: jcode
```

## Qwen Code

`harness: qwen` runs the agent through [Qwen Code](https://github.com/QwenLM/qwen)
(`npm install -g @qwen-code/qwen-code`). It drives the `qwen` CLI in ACP mode
(`qwen --acp`).

```yaml
executor:
  harness: qwen                # aliases: qwen-code
  model: qwen/qwen-2.5-coder
```

CLI flags such as `--harness qwen` and `--model <id>` can override or supply
missing executor values.

## Custom ACP agents

`harness: acp:<slug>` runs any configured Agent Client Protocol server command.
Register commands in `~/.omnigent/config.yaml` under `acp.agents`; the slug is
derived from the agent name.

Every ACP `session/prompt`, including Goose and Qwen prompts, carries
`params._meta["ai.omnigent/inputItemId"]`. Its value is the persisted user item
ID, already readable via `GET /v1/sessions/{id}/items` when the prompt arrives.
A `null` value means a synthetic or tool-recovery prompt without an initiating
persisted user item. A missing key indicates an older Omnigent version.

OpenClaw's Gateway ACP bridge is one such server. It rejects per-session
`mcpServers`, so disable Omnigent's MCP relay for that entry and let OpenClaw
use its own tools, routing, memory, and channels:

```yaml
acp:
  agents:
    - name: OpenClaw
      command: openclaw acp --url <gateway-url> --token-file <token-file>
      omnigent_mcp: false
```

Then run it with `omni run --harness acp:openclaw` or select `OpenClaw` in the
app. See the [OpenClaw integration guide](openclaw.md) for registry import,
Gateway setup, and compatibility details.

To offer a curated model picker for a custom ACP agent, explicitly reference a
named provider in its agent spec:

```yaml
executor:
  harness: acp:helper
  auth:
    type: provider
    name: team-gateway
```

Configure at least two distinct model IDs in that provider's family `models:`
map in `config.yaml`, for example `models: {default: model-a, fast: model-b}`.
Tier aliases resolve to concrete IDs. The provider default leads the picker;
session selections cannot add models to the configured list. A default-only
map leaves model switching unrestricted, and an unrelated global default
provider does not change custom ACP agents. An explicitly selected provider
must resolve successfully; configuration errors do not remove model restrictions.

With curation enabled, a model pinned in the spec or ACP-agent configuration
must also appear in the list. An unlisted default prevents launch even when a
valid override is selected; clearing a selection restores the approved default.

The ACP command still owns its gateway URL and authentication; this provider
reference supplies model choices, not credentials. Configure matching provider
definitions on the server and execution host. Select a model from the session
composer and send a turn to apply it through ACP without losing the live
session, provided the command supports ACP model switching. If the switch fails,
the turn reports an error without sending the prompt on the previous model.
Retrying attempts the switch again in the same session.

Set `OMNIGENT_ACP_ENV_UNSET` on the execution host to a comma-separated list of
environment variable names to remove from the ACP command's environment. The
setting propagates through the runner and affects newly spawned commands.

## Local OS access

Declare `os_env` only for agents that need local file/shell tools.

```yaml
os_env:
  type: caller_process
  cwd: .
  sandbox:
    type: linux_bwrap
    write_paths:
      - .
    allow_network: true
```

For `harness: claude-sdk`, an active sandbox contains the entire Claude CLI
and its descendants, including inline skill shell expansion (``!`command` ``),
hooks, and plugin subprocesses. Both system-installed and SDK-bundled CLIs use
the same launcher. A sandbox resolution or launch failure stops startup;
`OMNIGENT_CLAUDE_SDK_NO_SANDBOX` cannot bypass a requested sandbox. Bash is
available in the contained CLI so skills can execute their shell commands.
Native Bash calls pass an Omnigent `PreToolUse` policy gate even when Claude's
permission mode approves tools automatically; Claude's own permission rules
remain in force.
Claude's own Bash sandbox is separate from this outer process boundary.
Containment requires `linux_bwrap` or `darwin_seatbelt`. Windows
`windows_jobobject` provides process containment without filesystem or network
isolation and is rejected for sandboxed Claude SDK launches and callbacks.
Omitting `os_env` or selecting `sandbox.type: none` does not request this
boundary; skills, hooks, and local MCP commands can then run uncontained.
On Linux, the optional default CLI wrapper still checks the installed Python
runtime for mutable hard-link aliases. An integrity failure can stop startup
even when `os_env` is omitted. Reinstall a `uv tool` environment with
`uv tool upgrade --reinstall --link-mode copy omnigent` if this occurs.
Setting `OMNIGENT_CLAUDE_SDK_NO_SANDBOX` while requesting a sandbox raises a
startup error; use an explicit `sandbox.type: none` to opt out.

Model access is automatic; no model egress rule is needed:

```yaml
executor:
  harness: claude-sdk
os_env:
  type: caller_process
  cwd: .
  sandbox:
    type: auto
    write_paths: ["."]
    allow_network: false
```

The trusted parent derives the model host and gateway prefix from the selected
provider. It signs only HTTPS `POST` requests to that provider's
`/v1/messages` and `/v1/messages/count_tokens` routes, optionally with exactly
`?beta=true`. Requests must have matching CONNECT, TLS SNI, and Host authorities,
a session placeholder, and a bounded JSON body. The relay reconstructs upstream
headers before attaching the provider credential. Broader `egress_rules` cannot
expand this signing authority. Redirects, account APIs, and arbitrary model-host
paths receive no credential. Gateway thinking compatibility is preserved.

The CLI, sandboxed session terminals, and `sys_os_*` shell environments get this
model relay automatically, including when `allow_network: false`. They can make
inference requests using the placeholder; skills therefore have the session's inference
capability. Real model tokens and auth commands stay in the trusted parent. The
CLI, sandboxed session terminals, and `sys_os_*` shell environments use private
HOME/config/scratch directories. Home-relative Git, package-manager, and shell
configuration may therefore be unavailable in all three. Host Claude state and
credential files are excluded; conflicting filesystem grants stop startup. macOS
also denies Keychain service access. Bundled skills remain available; host Claude
state and plugins are not imported into the private home. Only bundled skills
and their supporting files are copied into a separate plugin directory. Keep
the original agent bundle, including its credential-bearing `config.yaml` and
MCP configuration, outside the sandbox workspace and read/write grants;
conflicting layouts fail before execution. Omnigent's Python runtime and
framework installation must also remain outside sandbox-writable paths.

Direct networking is disabled for these contained launches, including policies
that previously enabled it with `allow_network: true`. Additional ordinary
HTTP(S) access requires `egress_rules`; those requests do not receive the model
credential. API-key providers, explicit Anthropic bearer/OAuth tokens, and host
Claude OAuth credentials are supported. Host OAuth credentials are reread from
the credentials file or macOS Keychain; expired credentials require signing in
again. Databricks profile credentials refresh in the trusted parent. Arbitrary shell auth helpers, HTTP/nonstandard-port model endpoints,
and Bedrock/Vertex/Foundry transports fail closed. This automatic integration is
specific to `claude-sdk`; it does not change `claude-native` launches or other
harnesses' model-authentication policy.

Profile authentication requires the trusted Python profile-token helper on the parent's `PATH`; a profile
configured only through the Databricks CLI cannot start a sandboxed Claude worker.
The helper requires an absolute Python interpreter shebang, and its interpreter
and installed modules must stay outside sandbox write grants.
The parent retains any `DATABRICKS_CONFIG_FILE` selection. Managed Claude policy
remains in force, but managed configuration containing model credentials or
`apiKeyHelper` is rejected before it becomes readable by the CLI. Store model
credentials in the parent provider configuration instead. Validation includes
settings-only directories, settings drop-ins, and macOS device and per-user MDM
preference plists.

See [Claude sandbox CLI verification](CLAUDE_SANDBOX_TESTING.md) for the real CLI
test matrix, worker prerequisites, and reproducible commands.

On Linux, the `openai-agents` harness supports disposable copy-on-write mounts:

```yaml
executor:
  harness: openai-agents

os_env:
  type: caller_process
  cwd: .
  sandbox:
    type: linux_bwrap
    write_paths:
      - ./artifacts
      - path: ./dependencies
        copy_on_write: true

terminals:
  bash:
    command: bash
    os_env: inherit
```

Create `artifacts` and `dependencies` before starting the session. The agent
sees `dependencies` at its original path and can create, edit, rename, and delete
files there. `sys_os_*` tools, shell commands, and inherited terminals share those
changes, including across turns and terminal reopen. The host's original files
stay unchanged. Writes to `artifacts` persist normally. A string entry is
shorthand for `{path: ..., copy_on_write: false}`.

The disposable view belongs to the session's OS environment. Its changes are
discarded when that environment closes; they are not restored after a runner
restart. Separate sessions get separate views. Export anything to keep into a
persistent write path before closing the session. Overlay data uses temporary
memory-backed storage and consumes memory/swap as files are copied up.

<a id="copy-on-write-requirements"></a>

**Host requirements apply only to paths with `copy_on_write: true`.** Ordinary
`read_paths` and persistent `write_paths` retain their existing sandbox
requirements; they do not need OverlayFS or Bubblewrap 0.11's overlay options.
The requirements are checked on the machine running the sandbox, not the UI:

- **Bubblewrap 0.11+**, providing `--overlay-src` and `--tmp-overlay`.
- **Unprivileged OverlayFS mounts with `userxattr` support.** These are supported
  by upstream Linux **5.11+**; some distributions backport them to older kernels.
  The temporary upper layer has an additional requirement below.
- **tmpfs `user.*` extended attributes**, added upstream in **Linux 6.6**,
  for Bubblewrap's temporary upper layer. The upstream baseline for this
  implementation is therefore **6.6+**, or equivalent distro backports of both
  features. Older tmpfs can allow mounting but fail later directory operations.
- **Kernel facilities:** user/mount namespaces (`CONFIG_NAMESPACES`,
  `CONFIG_USER_NS`), OverlayFS (`CONFIG_OVERLAY_FS`, built in or an available
  module), and tmpfs with extended attributes (`CONFIG_TMPFS`, `CONFIG_TMPFS_XATTR`).
- **Host permission to use those facilities:** sufficient `user.max_user_namespaces`
  and `user.max_mnt_namespaces` quotas, and `kernel.unprivileged_userns_clone=1`
  on distributions that expose that switch. AppArmor, SELinux, seccomp, or an
  enclosing container must allow namespace creation/entry and OverlayFS mounts.
  For example, Ubuntu 24.04's AppArmor restrictions can block unprivileged user
  namespaces even on a recent kernel; use an administrator-approved policy for
  the sandbox launcher. Omnigent does not change host security settings.

Omnigent attempts the actual mounts and tests tmpfs user extended attributes
when initializing a copy-on-write environment. It does not reject a working
distro backport based on `uname`, or accept a host solely because its kernel is
new enough. Failure reports the running kernel,
these prerequisites, and Bubblewrap's original error. Unsupported hosts fail
before running tools in that environment; they never fall back to writing the
original directory. A missing or unlaunchable Bubblewrap binary and a mount
startup timeout also produce copy-on-write-specific errors.

To check support, run this as the same user and inside the same container/VM as
the runner, from a directory containing an existing `dependencies` folder:

```bash
uname -r
bwrap --version
cow_probe_dir=$(mktemp -d)
bwrap --unshare-user --ro-bind / / \
  --overlay-src "$PWD/dependencies" --tmp-overlay "$PWD/dependencies" \
  --tmpfs "$cow_probe_dir" \
  -- python3 -c 'import os,sys,tempfile; f=tempfile.TemporaryFile(dir=sys.argv[1]); os.setxattr(f.fileno(), "user.cow_probe", b"1")' "$cow_probe_dir"
cow_probe_status=$?
rmdir "$cow_probe_dir"
test "$cow_probe_status" -eq 0
```

The probe should exit successfully without changing `dependencies`.
An unknown overlay option indicates an old Bubblewrap build. A namespace or
mount permission error can indicate host policy restrictions; an unsupported
filesystem/option can indicate missing kernel support. The original diagnostic
and the host's security logs distinguish these cases.

See the [Bubblewrap manual](https://github.com/containers/bubblewrap/blob/v0.12.0/bwrap.xml),
[kernel OverlayFS documentation](https://docs.kernel.org/filesystems/overlayfs.html),
and [Linux 6.6 tmpfs extended-attribute handlers](https://github.com/torvalds/linux/blob/v6.6/mm/shmem.c#L3711).

Copy-on-write paths must name existing directories. Nested copy-on-write roots,
persistent write paths inside a copy-on-write root, and `write_files` within one
are rejected. `os_env.fork` and sandbox overrides are also unsupported with
copy-on-write paths. A persistent parent with a copy-on-write child is supported.
Other harnesses are rejected because their native tools do not yet share the
session's mount namespace. File uploads, agent bundle downloads, local agent
config discovery, skill loading/reading, and session creation from `config_path` return an
explicit unsupported-operation error in copy-on-write sessions. Use `sys_os_*`
and inherited terminals for filesystem operations, and export results to a
persistent write path.

The lower directory should remain unchanged on the host while its overlay is
active; OverlayFS does not provide a snapshot of concurrent host edits.

To verify this example, ask the agent to write `dependencies/probe.txt` using
`sys_os_write`, then read and edit it in the inherited bash terminal. Ask the
agent to read the terminal's edit and save a copy under `artifacts`. From an
ordinary host terminal, confirm that `dependencies/probe.txt` was not created
and the exported artifact exists. Start a new session and confirm that its
`dependencies` view contains only the original files.

For trusted local development, examples may use `sandbox.type: none`:

```yaml
os_env:
  type: caller_process
  cwd: .
  sandbox:
    type: none
```

Prefer the narrowest filesystem and network access that supports the task. Do
not pass secrets through the environment unless the tool genuinely needs them.

You usually don't need to choose a `sandbox.type` — omit it and Omnigent picks
the platform default (`linux_bwrap` on Linux, `darwin_seatbelt` on macOS, or
`windows_jobobject` on Windows). Use
`type: auto` to explicitly request the platform-default sandbox backend:

```yaml
os_env:
  type: caller_process
  cwd: .
  sandbox:
    type: auto
```

`auto` and an omitted `type` resolve identically. `type: null` and `type: none`
both explicitly disable the sandbox. For a Databricks-provider `codex` agent,
leaving `os_env` or `sandbox` unset still uses the platform sandbox and the
signer's single model route. An explicit `none` or `null` runs without that
Omnigent sandbox and connects directly using the configured gateway and
auth command, or the Databricks profile fallback. The worker can access host
credentials and network resources available to its user; any outer host sandbox
still applies. `model_egress` and `executor.config.broker_gateway` require an
active sandbox and cannot be combined with this direct route.

For the full set of sandbox options, how to share one policy across `sys_os_*`
and terminals, and how to set up network egress rules, see the `sandbox:`
examples below and the sandbox source under `omnigent/inner/`.

`sandbox.docker_build` is an experimental boolean request for Linux bwrap
build support, and defaults to `false`. This release has no build engine:
setting it to `true` logs read-only prerequisite diagnostics and leaves the
existing sandbox restrictions intact. Unverified storage, launcher permissions
and shared resource accounting are reported as unavailable. It never connects
to a host Docker daemon. With the option absent or `false`, no build checks run.

Runner-local `sys_os_read`, `sys_os_write` and `sys_os_edit` calls reuse a helper
within a session when the environment spec, sandbox mounts and inherited
environment values remain unchanged.
Calls configured with `sandbox.credential_proxy` use a disposable environment for
each runner-local tool invocation. Credential sources resolve at helper startup;
snapshot and change-tracking reads share that helper with the requested operation.
A safe retry can start a replacement and resolve the sources again. The next tool
invocation starts a fresh helper, so these calls retain helper startup cost.
A `sys_os_shell` call retires that tool helper before returning, including on
success: shell descendants may outlive the command. The next tool call starts a
fresh helper. Shell calls therefore still incur helper startup cost; warm shell
reuse needs a complete per-request process lifetime boundary. This tool lease
policy does not change shared copy-on-write environments or forked environments.

Inner harness adapters reject `windows_jobobject`, including the Windows
default, because it cannot enforce the requested filesystem and network
boundaries. Confined harness processes require a supported Linux or macOS
backend. Codex checks these capabilities during session initialization, before
starting its worker. Claude SDK containment also requires a system-installed or SDK-bundled CLI;
`OMNIGENT_CLAUDE_SDK_NO_SANDBOX` cannot bypass a requested sandbox.

The Copilot, Cursor, Hermes, and Antigravity inner adapters cannot install
process confinement and reject requests for it. Supplying `os_env` without a
sandbox type selects the platform default, which these adapters also reject.
Choose a sandbox-capable harness for confinement. Use an explicit
`sandbox.type: none` only when unrestricted execution is intended.

The framework-created `web_fetch` researcher inherits its parent's harness and
requests the platform-default sandbox when the parent has no `os_env`.
On Copilot, Cursor, Hermes, and Antigravity, that researcher therefore refuses to start.
Use a sandbox-capable harness for this confined research path.

ACP, Claude SDK, Codex, Goose, Kimi, Pi, and Qwen worker containment supports
`os_env.type: caller_process` and rejects `fork`, `start_in_scratch`, and
`sandbox.git_ssh`. Worker `egress_rules` are supported by Codex and Claude SDK.
Worker `credential_proxy` requires Codex's supported brokered gateway
configuration or Claude SDK's owned worker environment and credential broker.
When a later turn supplies a changed OS policy, the runtime replaces its retained
worker before running that turn so the new policy reaches a fresh process.
Launch-policy overrides such as `enforce_sandbox` are reapplied before deriving
the spawn environment, including after an agent revision changes.
Whole-process `allow_network: false` denies direct external network connections
from the worker. Supported brokered inference, including Claude SDK's owned
model broker, can remain available without granting direct provider connections.

Claude SDK routes supported HTTP egress and credential injection through an
owned broker outside its confined worker. Direct CLI preparation without an
owned worker environment rejects these settings. `sys_os_shell` shares the
agent's primary `os_env`; it cannot substitute for worker containment.

- For HTTP egress on the primary worker policy, use Claude SDK's owned broker
  or Codex's supported egress configuration. Credentialed Codex operations
  require the [brokered Codex gateway configuration](#secretless-credential-proxy)
  below, including `broker_gateway: true` and its required gateway binding.
  Nonbrokered or signer-backed Codex is not a substitute for that configuration.
- For terminal-only HTTP or TCP egress without credentials, put `egress_rules`
  or `tcp_egress` in the terminal's own `os_env`. Terminal launches ignore
  `credential_proxy` and do not inject its credentials. Keep the primary
  worker's required confinement; terminal-local rules do not replace a worker
  egress boundary.

Inner workers cannot enforce `tcp_egress`. If that restriction must cover the
worker itself, there is no supported inner-harness migration yet. Retain the
restriction and treat the configuration as unsupported.

Relative `os_env.cwd` does not override a workspace selected by the runner.
Claude SDK additionally resolves a named relative directory such as `./project`
against the runner base when that base is still the selected workspace; `.`
continues to use the selected workspace. Other adapters retain the selected
workspace rather than applying that Claude-specific directory selection.
Claude's CLI-preparation callbacks already resolve named relative directories;
the SDK uses that prepared cwd for settings, credentials, execution, and transcript
lookup so the process runs in the directory its sandbox protects.
An absolute `os_env.cwd` must contain the selected session workspace; conflicting
absolute boundaries refuse launch. Codex skips optional provider discovery when
the worker policy blocks its loopback transport; configured providers still apply.

Sandbox launchers also grant read access to the installed `omnigent` Python
package. With an editable installation, this includes that package's source
directory even when it is outside the executable's installation roots. Existing
private scratch and vendor runtime-state write grants also remain.

### Secretless credential proxy

The credential-proxy machinery lets sandboxed framework tools authenticate to
external hosts without the real secret ever entering the sandbox: the mandatory
L7 egress proxy attaches the credential on the way out. It requires `egress_rules` and a
network-isolating backend (`linux_bwrap` or `darwin_seatbelt`). See
`designs/SANDBOX_CREDENTIAL_PROXY.md` for the full type table.

Inner workers accept `sandbox.credential_proxy` with Codex's supported brokered
gateway configuration or Claude SDK's owned worker environment and credential
broker. Direct Claude CLI preparation without an owned worker environment,
nonbrokered Codex, and other inner adapters reject these policies. The general
proxy types described below do not imply support for launching an inner worker
with them.

The `databricks_cli` type is for framework tools, not inner workers. It proxies
the Databricks CLI. List the profiles to
proxy; only those are materialized into the sandbox (with placeholder tokens)
and swapped by the proxy. As with every other credential-proxy type, you must
list each workspace host in `egress_rules` yourself — the proxy does not widen
egress on its own. OAuth tokens are refreshed for the life of the session.
Requires the `databricks` extra and `linux_bwrap` (the Go CLI ignores
`SSL_CERT_FILE` on macOS, so `darwin_seatbelt` is rejected).

```yaml
os_env:
  type: caller_process
  cwd: .
  sandbox:
    type: linux_bwrap
    egress_rules:
      - "* pypi.org/**"                              # your other egress needs
      - "* dbc-87654321-dcba.cloud.databricks.com/**"  # the proxied workspace
    credential_proxy:
      - type: databricks_cli
        profiles: [dbc-87654321-dcba, oss]
        default: dbc-87654321-dcba   # optional; sets DATABRICKS_CONFIG_PROFILE
```

Inside the sandbox, `databricks --profile dbc-87654321-dcba current-user me`
works; the sandbox holds only `oa_cred_*` placeholders, never a live token.

A sandboxed `codex` executor can use an HTTPS gateway through the same proxy.
Bind the gateway host with `https_bearer`, set `env` to
`OMNIGENT_CODEX_GATEWAY_TOKEN`, and allow the gateway's exact Responses route.
The runner replaces the provider's auth command with a fixed command that
prints only the placeholder. The trusted parent reads the protected source and
renews its token; Codex receives a private home without host auth or provider
configuration. A locked profile requires an explicit `broker_gateway: true`;
missing or mismatched bindings prevent launch. Nonbrokered gateway profiles
retain their existing authentication only when `credential_proxy` is absent;
configuring it on a nonbrokered Codex worker prevents launch.

```yaml
executor:
  model: gpt-daybreak-blue-latest
  auth:
    type: provider
    name: locked-model
  config:
    harness: codex
    broker_gateway: true
    web_search: false
    disable_native_tools: true
os_env:
  type: caller_process
  sandbox:
    type: darwin_seatbelt # or linux_bwrap
    egress_rules:
      - "POST model.example.com/cyber/v1/responses"
    credential_proxy:
      - type: https_bearer
        target: model.example.com
        env: OMNIGENT_CODEX_GATEWAY_TOKEN
        source:
          unix_socket: /private/model-token.sock
          refresh_interval_seconds: 300
```

Configure this provider in the host's `~/.omnigent/config.yaml`:

```yaml
providers:
  locked-model:
    kind: gateway
    openai:
      base_url: https://model.example.com/cyber/v1
      wire_api: responses
      auth_command: "false" # required by the provider schema; locked mode replaces it
      models:
        default: gpt-daybreak-blue-latest
```

Before a release includes gateway broker support, the minimum runner build is
[8ee1f8558f](https://github.com/omnigent-ai/omnigent/commit/8ee1f8558fc8f5e86244e8ac9bbcb1189eb6e375)
or a later build containing that implementation. Upgrade every runner that can
launch the profile before enabling it. Older runners
ignore `broker_gateway` and retain legacy authentication behavior. Keep the
provider's `auth_command: "false"` exactly as shown: an older runner then fails
authentication instead of running a real token command. The setting alone
does not protect an older runner. Verify a real turn and a resumed turn on
the upgraded runner before rollout.

The locked profile replaces `false` with the brokered placeholder command
before Codex starts. Other uses of this provider run `false` and fail
authentication.

The reserved gateway binding requires a placeholder-bearing HTTPS request on
port 443 in both the Codex relay and the Omnigent OS-tool proxy. A bare request
or plaintext HTTP request receives no bearer.

The socket path must be absolute and outside sandbox read/write grants. A
separate trusted issuer must serve `GET /token` and refresh the bearer; Omnigent
does not start that issuer. Keep its code, dependencies, configuration, and
credential storage outside sandbox write grants. Locked Codex profiles must set
`web_search: false` and `disable_native_tools: true` so their shell and file
operations use Omnigent tools and policies. Missing or unsafe settings prevent
launch.

### Named TCP egress from a sandbox

For runnable CLI checks on macOS and Linux, see the
[local Python HTTP listener and public SSH examples](../examples/tcp-egress/README.md).

`sandbox.tcp_egress` permits a sandbox to open an opaque TCP stream to one
named, exact host and port without giving it general network access. The
parent resolves DNS on each connection, checks **every** returned address
against the route's policy, and dials a pinned address. The sandbox cannot
choose the dialed IP or port. This setting supplies **no credentials** and
does not verify the server's identity: configure TLS or host-key verification
in the client.

```yaml
os_env:
  type: caller_process
  cwd: .
  sandbox:
    type: auto # linux_bwrap or darwin_seatbelt
    allow_network: false
    tcp_egress:
      - name: analytics_db
        host: db.internal.example
        port: 5432
        allowed_cidrs: [10.42.0.0/16]
      - name: git_host
        host: github.com
        port: 22
terminals:
  shell:
    command: bash
    os_env: inherit
```

Upgrade the server, host, and session runner to builds with TCP egress support
before using this field. The server requires both connected runtimes to advertise
the `tcp_egress` capability and rejects older builds before launch or initialization,
including routes in sub-agents and terminal environments. Updating only the server
is insufficient. Keep `allow_network: false` explicit so an older server and runner
that ignore `tcp_egress` still deny direct networking.

The parent resolves DNS on every connection. A public DNS name that resolves
to a private address is **denied by default**; permit the smallest relevant
private CIDR explicitly with `allowed_cidrs`. **Every** A/AAAA answer must
match the CIDRs when specified; a mixed public/private answer is denied unless
every address is explicitly allowed. The chosen IP is pinned for the dial,
so a later DNS change cannot redirect an established connection.
Loopback, link-local, metadata, cloud control addresses, and mixed
allowed/blocked DNS answers remain denied. The broker permits up to eight
concurrent streams per sandbox. Each stream has a 30-minute lifetime, a
five-minute idle limit, and a 2 GiB total-transfer limit; the connector exits
nonzero if the broker closes it early. A peer that stops reading for ten
seconds also closes the stream, even if the idle limit has not elapsed.
A sandbox cannot configure
`tcp_egress` and HTTP `egress_rules` together: even a different DNS name
could lead to the same HTTP endpoint and bypass method/path restrictions.
Opaque routes on ports 80/443 are also rejected. Clients
that support a stdin/stdout proxy can run
`omnigent-egress-connect analytics_db` from `sys_os_shell` or an inherited
sandboxed terminal. For example, OpenSSH can use
`ssh -o 'ProxyCommand=omnigent-egress-connect git_host' git@github.com`
with the `git_host` route above, a separately available SSH credential, and
its own pinned host key.

On `linux_bwrap`, hostname routes on unprivileged ports (`>= 1024`) also work
for clients that connect directly to `host:port` without `HTTP(S)_PROXY` or
`omnigent-egress-connect`:

- Each distinct hostname gets its own loopback IPv4 address from
  `127.254.0.0/16` in a read-only `/etc/hosts` overlay (a launch-time snapshot
  preserving the host's original `/etc/hosts` entries, or `127.0.0.1 localhost`
  if `/etc/hosts` is unreadable), with an in-namespace TCP relay bound on each
  granted port.
- Multiple hostnames can share the same port, multiple ports on one hostname
  share its loopback IP, and TLS SNI / server certificate verification stay
  intact end-to-end (no MITM).
- Redirected hostnames resolve to loopback for all ports inside the sandbox;
  the broker's existing concurrency, idle, session, and transfer limits still
  apply.
- Raw IP routes, privileged ports (`< 1024`), ambiguous duplicate `(host, port)`
  routes (logged as a warning), and `darwin_seatbelt` (macOS) continue using
  `omnigent-egress-connect`.

Secretless PostgreSQL credentials still require the separate PostgreSQL
capability. Native Codex workers and sandbox backends other than
`linux_bwrap` and `darwin_seatbelt` reject `tcp_egress` rather than silently
discarding the route. Native launchers that have not started a TCP broker
also fail at spawn rather than retaining direct network access. Git SSH
bindings can coexist with named TCP routes;
HTTP `egress_rules` cannot coexist until an explicit overlap policy exists.

### Git over SSH from a sandbox

`sandbox.git_ssh` grants one Git repository and one SSH operation at a time.
The trusted parent runs OpenSSH with the private key. The sandbox receives a
Git transport helper and a private Unix socket; it cannot read the key or
connect directly to the SSH host. Use a read-only deploy key for `fetch` when
the server supports one.

```yaml
os_env:
  type: caller_process
  cwd: .
  sandbox:
    type: auto # resolves to linux_bwrap or darwin_seatbelt
    git_ssh:
      - host: github.com
        port: 22
        username: git
        repository: my-org/my-repo.git
        operations: [fetch]
        identity_file: /home/runner/.ssh/my-repo-deploy-key
        known_hosts_file: /home/runner/.ssh/github-pinned-host-key
```

The `known_hosts_file` must contain one exact host key entry for `host`, for
example `github.com ssh-ed25519 <public-key>`. Record the expected key through
a trusted channel; do not accept an unverified `ssh-keyscan` result. Keep both
files outside sandbox read and write paths. Use literal absolute file paths;
`~` is not expanded. The same binding can be used from
`sys_os_shell` and sandboxed terminals. Run `git clone
git@github.com:my-org/my-repo.git` or `git fetch` as usual. Add `push` to
`operations` only for a write-capable key, and add separate bindings for
submodules or other repositories.

DNS names are resolved by the parent for each connection, and every returned
address must be allowed. Public addresses need no extra setting. For a private
SSH server, set `allowed_cidrs` on that binding to the narrow network range
that contains its addresses. The parent pins the chosen address for the SSH
connection and verifies the SSH host key against the configured name.
Loopback remains blocked unless a local development binding uses a loopback IP
literal, its exact `/32` CIDR, and `allow_loopback: true` together. Do not use
that option for a shared or production SSH server.

This grant covers Git's `git-upload-pack` and, when explicitly allowed,
`git-receive-pack`. It does not grant a shell, arbitrary SSH commands, or Git
LFS HTTP authentication. Local `linux_bwrap` and `darwin_seatbelt` sandboxes
support it; other backends reject the setting.

### Refreshing proxy credentials

File and Unix socket credential sources can opt into renewal with
`refresh_interval_seconds`. The trusted parent re-reads the source on the first
request after that interval; sandbox placeholders stay the same. For example,
a local token broker can mint replacement GitHub App tokens before they expire:

```yaml
credential_proxy:
  - type: gh_basic
    source:
      unix_socket: /private/broker.sock
      refresh_interval_seconds: 60
```

The parent makes an HTTP `GET /token` directly over the Unix socket. The broker
must return HTTP 200 with a non-empty, single-line token (at most 64 KiB).
Redirects are not followed, no shell or external executable is involved, and
one five-second deadline covers connection setup, headers, and the response
body, including responses that trickle in slowly. Host bindings from one source
declaration share a cache and one in-flight refresh. Concurrent proxy requests
await the same result or failure without occupying additional worker threads;
cancelling one request does not cancel the refresh for other requests.

Keep the broker socket and its private key outside sandbox read/write paths.
Refresh sources require absolute paths and an active Linux bubblewrap or macOS
Seatbelt policy. The runtime rejects sources whose paths, symlink targets, or
parent directories fall inside sandbox read/write grants or the workspace, even
when the workspace is read-only. Hard-linked files and sockets are rejected.
Canonical source paths stay protected through launcher serialization: Linux
rejects mounts that expose them, including implicit toolchain mounts; macOS
denies file access and Unix-socket connections even under implicit read grants.
These protections also apply to startup-only Unix socket sources. Existing
startup-only file, environment, and command sources are unchanged.

Source checks run before startup resolution and every refresh. A symlink source
must retain its original canonical target for the session; replacing the file
atomically at the same canonical path remains supported. The trusted broker must keep its own code,
configuration, and dependencies outside sandbox-writable paths too.
Choose an interval shorter than the minimum remaining lifetime of tokens
returned by the source. A failed refresh fails the request; it does not reuse
an old credential. Proxy requests receive a sanitized HTTP 502 on source failure,
and a later request retries after the shared attempt finishes. The broker must
be ready before the helper starts: a source failure during startup prevents
launch, rather than producing a recoverable request-time 502. Without a refresh
interval, sources resolve once at startup.
Environment sources cannot refresh because a running process inherits a fixed
environment. Shell command sources remain startup-only: a sandbox might otherwise
replace a script or dependency before the trusted parent executes it again. Use
a private broker for renewable credentials instead.

## Tools

Tools are declared under `tools` by name.

### Uploaded-agent compatibility

HTTP-uploaded agent bundles cannot declare server-side Python or TypeScript
source-file tools, server-side callable tools, unregistered policy handlers, or
absolute/escaping working directories. This includes terminals and nested
agents. These restrictions apply on multi-user servers and, starting in 0.19.0,
on local single-user servers too, including bundles uploaded by `omnigent run`.
Loopback requests can originate from agents as well as the operator.

Uploaded bundles also cannot declare absolute, `~`, or `..` entries in
`os_env.sandbox` `read_paths`, `write_paths`, or `write_files`. A host that
needs to expose paths outside the workspace lists absolute paths under
`runner.sandbox_grants.read_paths` / `write_paths` in its own `config.yaml`
(`$OMNIGENT_CONFIG_HOME/config.yaml`, default `~/.omnigent/config.yaml`). The
runner adds them to every agent, terminal, and nested agent with an
`os_env.sandbox` block that the host runs.

Invalid uploads return HTTP 400 before tools or policy handlers are imported.
Existing uploaded agents using these features also fail bundle validation when
adding, updating, or deleting MCP-server settings; rejected edits leave the
stored bundle unchanged. The agent configuration read/patch endpoints enforce
the same validation on legacy bundles.

To migrate an existing uploaded agent:

1. Expose its custom tools through an MCP server and replace the source-file
   tool entries with `type: mcp` entries, as shown below. Update nested agents too.
2. [Register custom policy handlers on the server](POLICIES.md#setting-up-server-wide-policies)
   and change working directories to relative paths contained in the workspace.
3. Replace the session's bundle through `PUT /v1/sessions/{id}/agent`, or upload
   the corrected bundle and start a new session. Installing an agent version
   alone does not rewrite existing sessions.
4. Make subsequent MCP configuration changes on the migrated agent. Removing an
   MCP server from an old agent does not bypass bundle validation.

Use operator-registered agents (`omnigent server --agent ./my-agent`) for trusted
in-process tools, or MCP/client tools for uploaded agents.
`omnigent run ./my-agent --no-session` starts a dedicated local server with
trusted startup registration and creates its session from that registration. Direct trusted
in-process callers retain the explicit
`validate_agent_bundle(..., enforce_handler_allowlist=False)` opt-out; HTTP
requests cannot select it. Changing a tool's declared runtime alone is not a
migration: client tools require a client-provided implementation.

### MCP server

```yaml
tools:
  github:
    type: mcp
    command: uv
    args:
      - run
      - python
      - -m
      - my_package.github_mcp
    tools:
      - search_issues
      - get_pull_request
```

MCP tools can also point at a remote URL:

```yaml
tools:
  docs:
    type: mcp
    url: https://example.com/mcp
    headers:
      Authorization: Bearer ${TOKEN}
```

### Python function tool

```yaml
tools:
  summarize_file:
    type: function
    description: Summarize a local text file.
    callable: my_package.tools.summarize_file
    parameters:
      type: object
      properties:
        path:
          type: string
      required: [path]
```

For client-provided tools, use `runtime: client` and do not set `callable`.

### Linux desktop keyrings

The host and runner inherit `DBUS_SESSION_BUS_ADDRESS` and `XDG_RUNTIME_DIR`
to resolve credentials stored by `omnigent setup`. Restart the host from the
desktop session after changing these values. The keyring must be available
and unlocked.

Headless harnesses do not inherit these desktop variables by default. For a
trusted harness that performs its own keyring lookup, such as Goose configured
with `goose configure`, explicitly opt out of the sandbox and request them:

```yaml
os_env:
  type: caller_process
  sandbox:
    type: none
    env_passthrough: [DBUS_SESSION_BUS_ADDRESS, XDG_RUNTIME_DIR]
```

Unsandboxed terminals retain their declared/inherited desktop environment.
Active sandboxes remove the host bus address even when it appears in
`env_passthrough`, and supply a private, writable `XDG_RUNTIME_DIR` instead of
the desktop directory. Configure authentication separately for sandboxed
harnesses; the desktop keyring is not an available credential source there.

Environment filtering alone does not isolate the keyring. Desktop addresses
can be discovered without these variables; socket/filesystem access and process
isolation must enforce the boundary. Do not grant host desktop runtime paths to
untrusted sandboxes. `sandbox.type: none` deliberately provides no OS isolation.

### Tool sandbox containers

Local Python tools can run inside a container image by declaring a sandbox image.
Use `container_image` for new specs; `docker_image` remains accepted as a
deprecated alias for backwards compatibility. Set `container_runtime: podman` to
run the image with Podman instead of Docker.

The runtime can also be set globally via the `OMNIGENT_CONTAINER_RUNTIME`
environment variable (accepted values: `docker`, `podman`). The per-agent
`container_runtime` YAML key takes precedence over the environment variable.

```yaml
tools:
  sandbox:
    container_image: python:3.12-slim
    container_runtime: podman  # optional; defaults to docker (or OMNIGENT_CONTAINER_RUNTIME)
```

### Sub-agent tool

```yaml
tools:
  reviewer:
    type: agent
    description: Review proposed code changes.
    prompt: |
      You are a careful code reviewer. Focus on correctness, tests, security,
      and maintainability.
    executor:
      harness: claude-sdk
      model: databricks-claude-sonnet-4-6
    os_env: inherit
    pass_history: true
    max_sessions: 2
```

Each sub-agent picks its own `executor.harness` and `model`, so an orchestrator
can mix harnesses by role — e.g. a `cursor` coder with a `claude-sdk`
reviewer:

```yaml
tools:
  coder:
    type: agent
    executor:
      harness: cursor      # Cursor model id (e.g. gpt-5, auto), not a databricks-* id
      model: gpt-5
```

Use `tools.<name>: inherit` to inherit a tool from a parent agent, or
`tools.<name>: self` / `spec: self` for a sub-agent that clones the parent spec.

## Policies

Policies can inspect requests, responses, tool calls, and tool results.

```yaml
policies:
  pii_guard:
    type: function
    handler: my_package.policies.pii_guard
    on: [request, response]
```

A factory can be configured with `factory_params`:

```yaml
policies:
  workspace_policy:
    type: function
    handler: my_package.policies.make_workspace_policy
    factory_params:
      allowed_hosts:
        - example.cloud.databricks.com
```

## Terminals

Terminals are named interactive shell environments that the agent can launch.

```yaml
terminals:
  bash:
    command: bash
    args: [-l]
    os_env: inherit
    allow_cwd_override: true
    allow_sandbox_override: false
    scrollback: 10000
```

Use `os_env: inherit` to give the terminal the same sandbox as the agent, or
alias a shared `sandbox:` block so `sys_os_*` and the terminal enforce the same
policy. Keep `allow_sandbox_override: false` unless you intend to let the
launcher weaken the sandbox at launch time.

## Tool groups

Several framework-owned tool groups register on every agent without any
declaration. Each one has a `tool_groups` key so an agent can drop a group it
cannot use — a headless sub-agent has no embedded browser to drive, and a
byte-bounded provider counts every advertised tool against its limit. The
`files` group is the exception: it is off until an agent turns it on.

```yaml
tool_groups:
  browser: false          # browser_navigate / _snapshot / _click / _type / _screenshot
  scheduled_tasks: false  # sys_scheduled_task_create / _list / _update / _delete, sys_reminder_set
  comments: false         # list_comments / update_comment
  policies: false         # sys_add_policy / sys_policy_registry
  agent_discovery: false  # sys_agent_get / sys_agent_download / sys_agent_list
  journal: false          # sys_journal_read / _write_plan / _write_status / _write_note, sys_workflow_request_input / _save / _load / _list
  projects: false         # sys_project_* / sys_session_update
  user_inbox: false       # sys_user_inbox_post / sys_user_inbox_list / sys_user_inbox_withdraw
  memory: false           # memory_search / _get / _list / _write / _delete
  files: true             # sys_files_upload / sys_files_list / sys_files_download (off by default)
  spaces: false          # sys_space_* (spaces: describe, create, records, actions, comments, revisions)
```

Every group except `files` defaults to `true`, so omitting the block changes
nothing; `files` defaults to `false`, so an agent that shares files with the
user sets `files: true`. Values
must be booleans and group names must match exactly; a typo fails the load
rather than silently leaving the group registered. The `journal` group also
requires the server's `workflows` feature flag, which defaults on. To disable
workflows for all agents, append `-workflows` to the server's
`OMNIGENT_FEATURES`. The `user_inbox` group, which
lists the owner's Inbox and can post or withdraw the session's own items, requires
the server's `user_inbox` flag. It defaults on; turn it off with `OMNIGENT_FEATURES=-user_inbox`.
The `spaces` group requires the server's `spaces` feature flag, which
defaults off; enable it with `OMNIGENT_FEATURES=spaces` on the server.
Disabling `browser` also
drops the embedded-browser guidance from the composed system prompt, and
disabling `journal` also drops the `/workflow` and `/save-workflow` skills (see
[Session journal](session-journal.md)), and disabling `spaces` drops the
agent-facing `space` skill. The block is read the same way from a
`config.yaml` bundle and a single-file agent YAML.

The `memory` group is the long-term memory tools. It applies only when the server
has memory turned on (`OMNIGENT_FEATURES=memory`); otherwise no agent gets them,
whatever the spec says. The tools persist across sessions, harnesses, models and
forks, and belong to the signed-in user: the server decides whose memory it is,
never the agent. They are refused in a session shared with anyone who can add
input. Two kinds of spec get `memory: false` by default, and setting `memory: true`
on them is an error:

- Specs that still declare the deprecated `hindsight_*` builtins, with a warning.
  Configure Hindsight as the server's memory backend instead with
  `omnigent server --memory-backend hindsight`.
- Specs with their own local tool or MCP server named like a memory tool, which
  keep that tool. See [MEMORY.md](MEMORY.md).

The `files` group shares files through the current session's file resources
(`/v1/sessions/{id}/resources/files`). `sys_files_upload` stores a file from
inside the session workspace, `sys_files_list` lists the session's files, and
`sys_files_download` returns a stored file's content as text, so it suits text
files rather than binary ones. The group is off by default: an agent turns the
tools on with `tool_groups.files: true`, and they cannot be listed under
`tools.builtins`. They don't need `os_env`: an agent without one can still
upload from its session workspace. `files: true` alongside the removed
`upload_file`, `list_files` or `download_file` builtins is an error, because a
policy written for the old names would not match the new ones. Remove those
entries and rename such policy selectors to the `sys_` names.

`agent_discovery: false` is rejected while `spawn: true` or the
`scheduled_tasks` group is on: `sys_session_create` and
`sys_scheduled_task_create` take an `agent_id` the model looks up with
`sys_agent_list` / `sys_agent_get`.

The session read tools (`sys_session_list` / `sys_session_get_history` /
`sys_session_get_info`), `sys_session_rename`, `sys_session_compact`, `ui_open_file`, and `sys_cancel_task`
have no key: any agent in a multi-agent session needs the reads, and async work
handles point at the cancel tool. [`ui_open_file`](agent-ui-api.md) asks current
session viewers to open a workspace-relative file without switching sessions.
`sys_session_compact()` queues compaction of the calling session after its turn
ends. Save essential working state first, call it directly, then finish the turn.
Pending requests coalesce; a queued result confirms acceptance, not completion.
A pending request has no time limit; stopping, clearing or deleting the
session, or restarting the runner, drops it.
It uses the existing compaction support in Claude SDK and native Claude, Codex,
OpenCode, Cursor, Pi, Hermes, Qwen and Devin. Other harnesses return an error.

## Complete example

```yaml
name: coding_agent
prompt: |
  You are a coding agent. Inspect files before editing, run targeted tests, and
  summarize changes with validation results.

executor:
  harness: claude-sdk
  model: databricks-claude-sonnet-4-6
  auth:
    type: databricks
    profile: oss

async: true
cancellable: true

os_env:
  type: caller_process
  cwd: .
  sandbox:
    type: linux_bwrap
    write_paths: [.]
    allow_network: true

terminals:
  zsh:
    command: zsh
    args: [-l]
    os_env: inherit
    allow_cwd_override: true

tools:
  repo_search:
    type: function
    description: Search repository files for a pattern.
    callable: my_package.tools.repo_search
    parameters:
      type: object
      properties:
        query:
          type: string
      required: [query]
```

## Validation tips

- Keep examples free of secrets, workspace URLs, customer data, and private
  Databricks-only configuration unless the example is explicitly internal.
- Prefer `instructions: AGENTS.md` for long prompts that are shared with other
  tooling.
- Start from a bundled example such as `examples/polly/config.yaml` or
  `examples/debby/config.yaml` and remove tools you do not need.
- Run the YAML before publishing it:

  ```bash
  omnigent run path/to/agent.yaml -p "Say hello"
  ```
