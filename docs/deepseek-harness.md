# DeepSeek Harness (`harness: deepseek`)

`harness: deepseek` runs an agent through DeepSeek's official CLI,
[`@deepseek-ai/dsh`](https://www.npmjs.com/package/@deepseek-ai/dsh), over its
first-party SDK profile: `dsh --profile sdk`, a newline-delimited JSON-RPC 2.0
server on stdio whose `serverInfo.name` is `deepseek-harness-sdk-runtime`. No
third-party adapter is involved.

Aliases: `dsh`, `deepseek-harness`, `deepseek-sdk`.

```yaml
executor:
  harness: deepseek
  model: deepseek-flash          # optional on DeepSeek's own route; required on a gateway
  reasoning_effort: high         # low | medium | high | xhigh (see below)
```

## Install and authenticate

```bash
npm install -g @deepseek-ai/dsh     # or: omni setup -> DeepSeek Harness
```

`omni setup` offers the install, `dsh login`, and a summary of the three ways
the harness reaches a model:

1. **A gateway or provider entry** in `~/.omnigent/config.yaml` — any
   OpenAI-compatible endpoint, including a local vLLM. Omnigent mounts it as a
   provider route in the session overlay and attaches compaction to that route.
   When no explicit `executor.auth` or `inference.harnesses` binding is set,
   Omnigent selects the first compatible OpenAI-surface provider saved in
   `~/.omnigent/config.yaml` (the OpenAI default first, then the first saved
   compatible non-default entry, skipping incompatible subscription, Databricks,
   Bedrock, or CLI-config entries) ahead of `DEEPSEEK_API_KEY` or `dsh login`.
   An explicit `executor.auth` must name a provider (`type: provider`); `api_key`
   and `databricks` auth blocks are rejected.
   Gateway routes require an explicit model ID (`executor.model`,
   `inference.harnesses.deepseek.default_model`, or `openai.models.default`)
   rather than assuming an arbitrary endpoint serves DeepSeek's official
   catalog IDs.
   Unconfigured ambient credentials (`OPENAI_API_KEY`, `OPENROUTER_API_KEY`)
   never trigger gateway routing on their own.
2. **`DEEPSEEK_API_KEY`** in the environment — the built-in `deepseek-official`
   provider, whose catalog ships `deepseek-flash` and `deepseek-v4-pro`.
3. **`dsh login`** — `dsh` then reads its own credentials from `DSH_HOME`.

Omnigent never writes into the user's `~/.dsh/profiles/sdk`: each session gets
its own `DSH_HOME` with the stored credential files linked in, as the vendor's
SDK README asks.

## What the harness supports

| Capability | Behaviour |
|---|---|
| Omnigent tools | Bridged over MCP: the session overlay declares Omnigent's own MCP server (`sys_*`, `load_skill`, `web_*`, agent-declared servers, local tools), so tool names reach the model as `mcp__omnigent__<tool>` |
| Model override | Yes — `executor.model`, `HARNESS_DEEPSEEK_MODEL`, or a `/model` pick |
| Streaming | Per **step**, not per token: the SDK wire carries no token deltas, so the first sight of output is the committed `assistant/message` of each step. Reasoning blocks surface as reasoning, text as text, each rendered once |
| Policies | `ALLOW` / `ASK` / `DENY` through the inbound `approval/request`: a denying policy answers `rejected` without asking, otherwise the approval card decides. Only `allowed-once` permits a call, and an unanswerable ask fails closed |
| Elicitation | `user-question/ask` becomes a structured question card; one answer per question id, and a dismissal is `{"cancelled": true}`, never an approval |
| Interrupt | The wire has **no** prompt-cancel method, so an interrupt drops the subprocess; the next turn replays history with the interruption marker |
| Live queue | Yes — a mid-turn message is delivered as `session/prompt`, which `dsh` queues as its own later turn (`agent.followup`) |
| Tool-boundary steering | Not supported: `followup` starts a new turn rather than injecting at a tool boundary |
| Resume | Warm: `session/resume` reattaches a stored session; a declined resume rebuilds the conversation cold from the Omnigent transcript |
| Compaction | Surfaced from the `compaction/start` → `compaction/summary` → `compaction/end` bracket |
| Images | Native: an inline `data:` image becomes an encoded image block. An external image URL fails the turn loudly, because `dsh` cannot fetch it |
| Cost | `assistant/message.usage` per step, summed over the turn. The harness reports disjoint counts, so billed input is prompt + cache read + cache write |

Reasoning effort maps onto the four rungs `dsh` accepts for
`deepseek-official` (`off`, `low`, `high`, `max`): Omnigent's wider OpenAI
vocabulary resolves downward there, so `medium` spends `low` rather than `high`,
and `xhigh` maps to `max`. On an OpenAI-compatible gateway route (`llm-pi-ai`),
the session overlay declares `reasoningEfforts` when an effort is set so all
OpenAI rungs (`none`, `minimal`, `low`, `medium`, `high`, `xhigh`) pass through
intact.

## Why `dsh --profile sdk` and not an `acp_cli_harnesses.py` row

`dsh` also ships `dsh --profile acp`, and Omnigent's harness guide asks that an
ACP-speaking vendor CLI be added as one catalog row rather than a new inner
module. That row cannot carry this integration, verified through
`dsh 0.3.0-rc.4`:

| | `dsh --profile acp` row | `dsh --profile sdk` harness |
|---|---|---|
| Model selection | Rejected up front: ACP CLI rows own their auth and model selection (`omnigent/acp_cli_harnesses.py`), so a `/model` pick is refused | `executor.model` and `HARNESS_DEEPSEEK_MODEL` route the session |
| Gateway / vLLM routing | None — no Omnigent credential or `inference:` binding is wired | A provider route in the session overlay, with compaction attached to it |
| Images | `promptCapabilities.image: false` at the handshake | Native encoded image blocks |
| MCP transport | `mcpCapabilities` advertises HTTP only | Omnigent's own stdio MCP server, declared in the overlay |
| Resume | `COLD_ONLY` through `AcpExecutor` | `session/resume`, with a cold rebuild as the fallback |
| Structured questions | Not in the ACP surface | `user-question/ask` |
| Compaction / subagents | Not surfaced | `compaction/*` and `subagent.*` |

Upstream also does not keep a stripped `*-acp` row beside a full harness: the
built-in `devin-acp` row was removed once Devin had one, and the id survives
only as an alias (`omnigent/harness_plugins.py`). This integration follows that
precedent with a single canonical `deepseek` harness.

## Environment

The harness wrap reads these; the parent process sets them from the agent spec.

| Variable | Meaning |
|---|---|
| `OMNIGENT_DSH_PATH` | Path to the `dsh` binary; otherwise `PATH` and the usual global npm locations |
| `HARNESS_DEEPSEEK_MODEL` | Model id (required on gateway routes unless supplied per turn; defaults to `deepseek-flash` on `deepseek-official`) |
| `HARNESS_DEEPSEEK_CWD` | Workspace recorded on every session |
| `HARNESS_DEEPSEEK_BASE_URL` | OpenAI-compatible API root, selecting the gateway route |
| `HARNESS_DEEPSEEK_API_KEY` | Key for that route; a keyless endpoint gets a placeholder, which the provider plugin requires |
| `HARNESS_DEEPSEEK_WIRE_API` | `openai-completions` (default) or `openai-responses` |
| `HARNESS_DEEPSEEK_CONTEXT_WINDOW`, `HARNESS_DEEPSEEK_MAX_TOKENS` | Route limits (defaulting to `131072` / `32768` on gateway overlays) populated from `executor.context_window` or the provider's `openai.context_window` / `openai.max_output_tokens`; context window also sizes compaction headroom. Per-turn output caps follow `ExecutorConfig.max_tokens` → `extra["max_tokens"]` (request `max_output_tokens`) → `HARNESS_DEEPSEEK_MAX_TOKENS` → route/catalog default |
| `HARNESS_DEEPSEEK_OMNIGENT_MCP` | `0` keeps Omnigent's tools out of the overlay |
| `HARNESS_DEEPSEEK_OS_ENV` | Serialized OS-environment policy |
| `DEEPSEEK_API_KEY`, `DSH_HOME` | Passed through to the child for routes 2 and 3 |

## Memory and the session overlay

Every session writes one `--patch` overlay into its own scratch directory and
passes it as `dsh --profile sdk --patch <file>`. It contains only what the
session needs: the provider route and its compaction policy (gateway route
only), Omnigent's MCP server, the composed agent instructions as the system
prompt's persona suffix — so nothing is written into the user's workspace — and
`tool-plugin-manager: disabled` plus `action-cards.enabled: false` for managed
sessions. The scratch directory,
including the session `DSH_HOME`, is removed when the session closes.
