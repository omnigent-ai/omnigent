# `genie-native` — Native terminal harness for the Databricks Genie Code CLI

A terminal-native Genie harness (`harness: genie-native`, aliases
`native-genie` / `genie-code`) that embeds the **live interactive `genie` TUI**
in the Omnigent web UI. This is the full-terminal path that PR
omnigent-ai/omnigent#6109 anticipated (its headless `CodexExecutor` wrapper was
blocked on the CLI surface of genie 0.1.0-beta.2 — resolved in 0.4.x, which now
ships `resume`/`fork`/`app-server` subcommands).

Verified against `genie` v0.6.0.

## Architecture — a hybrid of the copilot and codex models

Genie has no remote-input channel on its CLI (its `app-server` experimental
subcommand is a protocol server, not a TUI control surface) — so **injection is
tmux bracketed paste** (the copilot-/goose-native model). It *does* persist a
rich codex-format session rollout per session under
`$GENIE_HOME/sessions/<Y>/<M>/<D>/rollout-<ts>-<uuid>.jsonl` — so **mirroring is
a file tail** (the qwen-/copilot-native model), with no pane scraping.

Unlike copilot, the vendor session id is **not assignable** (no `--session-id`
flag): the runner launches `genie --no-daemon`, then **discovers** the minted session
id from the rollout whose `session_meta` matches the workspace and this launch's
start time, and persists it as `external_session_id` for `genie resume <id>` on
re-launch. Genie creates the file only on the first turn, so discovery waits for
as long as the terminal lives.

```
web UI ──run_turn──► executor ──tmux paste──► genie TUI (runner-owned pane)
                                                  │ writes
                                                  ▼
web UI ◄──external_conversation_item── forwarder ◄── sessions/…/rollout-*.jsonl
```

| Concern | Mechanism |
| --- | --- |
| Launch isolation | `--no-daemon` — each managed terminal runs in-process, so a deleted workspace cannot poison the shared app-server daemon for later launches |
| Message injection | `bridge.inject_user_message` — `load-buffer` + `paste-buffer -p` (multi-line safe) + single Enter |
| Interrupt (Stop button) | `bridge.inject_interrupt` — `send-keys Escape` |
| Hard stop | `bridge.kill_session` — `tmux kill-session` |
| Transcript mirror | `forwarder.supervise_genie_forwarder` — byte-offset tail of the rollout file, durable cursor `genie_forwarder.json` in the bridge dir |
| Readiness | `bridge.wait_for_ready` — pane scrape; auto-answers the profile picker (Enter selects the highlighted last-used profile), then waits for the composer footer (`? for shortcuts`) |
| Session id | vendor-minted; discovered via `bridge.discover_new_rollout` (`session_meta` `cwd` + `timestamp` match), persisted as `external_session_id`; `genie resume <id>` when a matching rollout still exists |
| Working/idle | pane-activity watcher (`GENIE_NATIVE_TERMINAL_ROLE`) + `external_session_status` idle on `task_complete` / `turn_aborted` |

## Rollout records consumed (verified shapes, v0.4.1)

- `session_meta` — `payload.session_id` / `payload.cwd` drive discovery only;
  never mirrored. Genie also records its own sub-agents (e.g. the approval
  guardian) with the same `cwd`; discovery skips those by `parent_thread_id` /
  `source.subagent`.
- `response_item` `type: "message"`, `role: "user"` — `input_text` parts
  mirrored, except injected context blocks (`<environment_context>`,
  `<databricks_session_context>`, `<multi_agent_mode>`, `<user_instructions>`)
  and empty rows.
- `response_item` `type: "message"`, `role: "assistant"` — `output_text`
  mirrored; `custom_tool_call` / `custom_tool_call_output` and
  `role: "developer"` rows render in the embedded pane only.
- `event_msg` `task_complete` → `external_session_status` `idle` with
  `last_agent_message` (falling back to the buffered assistant text);
  `turn_aborted` is terminal too.
- `event_msg` `compacted` → `external_compaction_status` `completed`;
  `compaction_started` / `context_compaction_started` map to `in_progress`
  defensively.
- `event_msg` `token_count` / `item_completed` and `turn_context` /
  `world_state` / `token_usage_record` records are skipped — block-level
  mirroring only.

Message payloads carry `id` (`msg_…`), the dedup key + `genie:<id>` response
namespace; `event_msg` rows carry no `id` and dedup on a synthetic
`line:<ordinal>` key (rollouts are append-only, so line ordinals are stable
across cursor re-reads).

## v1 gaps (documented)

- **No MCP relay wiring** — copilot-/qwen-native expose Omnigent's `sys_*`
  tools to the vendor agent through `serve-mcp`; genie's CLI exposes no
  equivalent per-session `--additional-mcp-config`-style flag in 0.4.1, so the
  TUI runs vendor tools only.
- **No approval surfacing** — genie's `--ask-for-approval` prompts stay
  in-pane; the rollout has no permission-request record to key an elicitation
  on (same as copilot-native).
- **No fork-history rebuild** — a cloned session starts a fresh genie session.
- **Profile selection** is auto-answered with the last-used profile; pinning
  is possible via `terminal_launch_args: ["--profile", "<name>"]`.
- **Simultaneous launches** — two genie sessions started in the same workspace
  within 60 seconds of each other cannot be told apart by `session_meta`, so one
  could mirror the other's rollout. Later launches are never confused.
