# polymorph-gate

A single-agent example wiring the [Polymorph](https://github.com/walkthestars/polymorph) stdio MCP server (`polymorph mcp`) into Omnigent via `tools/mcp/polymorph.yaml`.

## What it does

When the agent delegates a source edit to Polymorph's `drive` MCP tool, Polymorph runs `review drive --tools --on-fail rollback` in a subprocess:

1. uses Polymorph's `act` model to edit the target `artifact_files` with line-hash checks so stale line numbers cannot slip through,
2. runs declared `verify_cmds` (and local LSP diagnostics when `[agent] lsp_error_gate = true` is set in Polymorph config),
3. sends the changed files and check output to a separate `review` model that never sees the `act` model's reasoning,
4. reverts its own edits byte-for-byte on any failure and returns `passed` plus structured event data in the tool response.

Omnigent's policy layer sees only the top-level `drive` call, not the commands inside it; `verify_cmds` and Polymorph's own tool calls run with your user privileges, and rollback is not a sandbox. Gate `drive` behind an `ASK` policy if untrusted inputs can trigger it.

## Layout

```text
polymorph-gate/
├── config.yaml               # claude-sdk agent configured to call `drive`
├── tools/mcp/polymorph.yaml  # stdio MCP server auto-discovered by Omnigent
└── README.md
```

## Run it

Install the prebuilt `polymorph` binary (`v1.1.3+`) from the [releases page](https://github.com/walkthestars/polymorph/releases/latest) (not published on crates.io), or use the installer:

```bash
curl --proto '=https' --tlsv1.2 -LsSf https://github.com/walkthestars/polymorph/releases/latest/download/polymorph-swe-installer.sh | sh
polymorph review demo   # optional offline check, no API key needed
```

Configure a Claude provider in Omnigent (`omnigent setup`), and set Polymorph's `act` and `review` models plus an API key (`api_key_env` or `api_key_cmd`) in `~/.config/polymorph/config.toml` or `./.polymorph/config.toml` (OpenAI-compatible or self-hosted endpoints). Polymorph sends no telemetry; file text goes only to the model endpoints you configure.

Then launch the example:

```bash
omnigent run examples/polymorph-gate/
```
