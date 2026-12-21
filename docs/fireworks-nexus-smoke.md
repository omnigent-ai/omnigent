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
