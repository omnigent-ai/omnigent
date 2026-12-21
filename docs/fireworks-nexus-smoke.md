# Fireworks / Nexus local smoke test

Omnigent talks to Fireworks through the Nexus endpoint
(`https://api.fireworks.ai/inference/v1`) using provider id `nexus` for
browser sign-in or `fireworks_ai` for the API-key fallback.
Codex uses OpenAI Responses; Pi and OpenCode use OpenAI Chat Completions.

## Sign in with Nexus (recommended)

Install and sign in once. Omnigent detects the login and runs
`nexus key export --stored-only` when a harness needs a token; it does not save
the Fireworks key in Omnigent's config or secret store.

```bash
curl -fsSL https://nexus.fireworks.ai/install.sh | bash
nexus login
```

Nexus login keys expire after 7 days by default. Run `nexus login` again when
prompted. This login path requires the Nexus CLI on the machine running the
harness; use another provider for remote sandboxes without that CLI.

## API key fallback

Export a Fireworks key (`fw_...`). Omnigent accepts either name (alias prefers
`FIREWORKS_API_KEY` when set):

```bash
export FIREWORKS_API_KEY=fw_...
# or: export FIREWORKS_AI_API_KEY=fw_...
```

## API smoke (no Omnigent server)

Checks both the Responses API used by Codex and Chat Completions used by Pi.

From the repo root:

```bash
./scripts/smoke_fireworks_nexus.sh
```

Optional: `SMOKE_MODEL=glm-latest ./scripts/smoke_fireworks_nexus.sh`

## Configure Omnigent

Interactive:

```bash
nexus login  # no-op when already signed in
omni setup   # Codex → Add → Nexus — browser sign-in
```

For the API-key fallback, choose **Other provider → Fireworks AI** instead.
The wizard pre-fills Nexus Auto (`auto`) and writes a tier map for Pi/Codex
(`/model`): `auto`, `glm-latest`, and `kimi-latest`. Direct open-model selection
requires an Enterprise plan; other plans should keep the default `auto`.

## Run a session on Nexus

```bash
omni run examples/polly/ --harness pi --model auto
# or start the host and use Pi's /model picker:
omnigent pi
```

Web UI (when the dev host is running): http://localhost:6767

## Automatic harness and model routing

With Nexus as the default OpenAI provider, Omnigent can choose an eligible
harness (`codex-native` or `pi-native`) and send model id `auto` to Nexus. Nexus
then chooses the concrete downstream model. The routing chip reports this as
`nexus-auto`, separate from Nexus's model choice. Claude is not a Nexus Auto
harness.

Automatic routing needs Nexus configured on the host that runs the harness. If
the optional judge is unavailable, Omnigent falls back deterministically to an
eligible ready harness; it never invents a model id or credential. Keep a pinned
harness or model by selecting Codex, Pi, `glm-latest`, or `kimi-latest` instead
of automatic.

An unpinned web session on a Nexus-qualified host starts with automatic harness
and model routing by default. No separate Databricks or external routing
backend is required. Selecting Codex or Pi pins the harness; selecting a model
pins inference. Remembered and project-configured agent, harness, and model
choices remain authoritative.

`/v1/info` reports `routing_sources.nexus_auto` only when this server process
has its own Nexus Auto routing client installed. Execution-host qualification is
separate and is exposed per host through `Host.nexus_auto` and
`Host.configured_harnesses`.

## Eligibility and execution location

The selected execution host reports Nexus capability without reporting provider
configuration or credentials. Its effective Codex/Pi inference binding must use
the Nexus endpoint, default to exact model `auto`, and support the harness wire
protocol. Codex requires Responses; Pi accepts the configured chat/Responses
protocol. Explicit provider bindings, model allowlists, and other provider
defaults win. Claude is not offered. Unknown readiness, missing binaries, and
missing sign-in do not qualify. A Pi-only ready host is supported.

Omnigent never borrows the execution host's credentials for a server judge.
A separately configured server-local judge can choose either eligible harness;
a failed, invalid, or timed-out judge produces a visible deterministic fallback
(Codex, then Pi) while still using Nexus `auto`. Failure of inference itself is
not a successful model selection: the harness reports the provider error and
keeps its configured provider/model rather than switching to another service.

Select Smart Routing in the new-session harness picker for automatic harness
selection. Select Codex or Pi to pin the harness, optionally keeping its model
on Smart Routing. Select `glm-latest` or `kimi-latest` to pin a concrete Nexus
model. `omnigent codex --smart-routing` and `omnigent pi --smart-routing` pin
the CLI and leave model choice to Nexus on the local execution host.

Codex's existing native subagent hook can redirect a child to an eligible Pi
harness in an automatic session. Pi has no native subagent interception hook;
Omnigent-managed child sessions use shared routing. Pinned child harnesses and
models remain authoritative. Managed sandboxes need their own compatible
provider binding and host report; a laptop-only login does not qualify them.
