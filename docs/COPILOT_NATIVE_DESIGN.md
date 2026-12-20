# `copilot-native` — Native terminal harness for the GitHub Copilot CLI

A terminal-native Copilot harness (`harness: copilot-native`, aliases
`native-copilot` / `github-copilot-native`) that embeds the **live interactive
`copilot` TUI** in the Omnigent web UI, instead of driving Copilot through the
SDK in-process (the existing `copilot` harness — `github-copilot-sdk`) or as an
`acp:` subprocess (`copilot --acp`, public preview).

Verified against `copilot` v1.0.122 (`npm i -g @github/copilot`).

## Architecture — a hybrid of the goose and qwen models

Copilot has no `--input-file` remote-input surface (its `/remote on` steering
routes through GitHub's web UI, not a local channel) — so **injection is tmux
bracketed paste** (the goose-/cursor-native model). But it *does* persist a rich
NDJSON event log per session at
`$COPILOT_HOME/session-state/<session-id>/events.jsonl` — so **mirroring is a
file tail** (the qwen-native model), with no pane scraping and no extension
bridge (pi-native's `--extension-preload` path was rejected: Copilot extensions
are experimental and approval-gated).

```
web UI ──run_turn──► executor ──tmux paste──► copilot TUI (runner-owned pane)
                                                   │ writes
                                                   ▼
web UI ◄──external_conversation_item── forwarder ◄── session-state/<id>/events.jsonl
```

| Concern | Mechanism |
| --- | --- |
| Message injection | `bridge.inject_user_message` — `load-buffer` + `paste-buffer -p` (multi-line safe) + single Enter |
| Interrupt (Stop button) | `bridge.inject_interrupt` — `send-keys Escape` |
| Hard stop | `bridge.kill_session` — `tmux kill-session` |
| Transcript mirror | `forwarder.supervise_copilot_forwarder` — byte-offset tail of `events.jsonl`, durable cursor `copilot_forwarder.json` in the bridge dir |
| Readiness | `bridge.wait_for_ready` — pane scrape; auto-answers the "Confirm folder trust" modal (Enter selects session-scoped "1. Yes"), then waits for the composer footer (`/ commands`) |
| Session id | deterministic UUIDv5 → `--session-id` on first launch, `--resume <id>` once `session-state/<id>/` exists (persisted as `external_session_id`) |
| Omnigent tools | shared `serve-mcp` relay via `--additional-mcp-config @<bridge dir>/mcp_config.json` |
| Working/idle | pane-activity watcher (`COPILOT_NATIVE_TERMINAL_ROLE`) + `external_session_status` idle on `assistant.turn_end` / `session.shutdown` |

## Event stream consumed (verified shapes)

- `user.message` — `data.content` mirrored when non-empty and `data.source !=
  "memory"` (memory-injection rows carry empty content anyway).
- `assistant.message` — `data.content` mirrored; tool calls
  (`tool.execution_*`, `toolRequests`) render in the embedded pane only.
- `assistant.turn_end` / `session.shutdown` → `external_session_status` `idle`
  with the last assistant text.
- `session.compaction_start` / `session.compaction_complete` →
  `external_compaction_status` `in_progress` / `completed` / `failed`
  (`data.success` discriminates). Unlike qwen, compaction rides this stream —
  no separate recording-tail mirror.

Each event carries a unique `id`; it doubles as the dedup key and `response_id`
namespace (`copilot:<id>`).

## Files

- `omnigent/harnesses/copilot_native/{main,bridge,forwarder}.py`
- `omnigent/inner/copilot_native_{executor,harness}.py`
- Runner: `_auto_create_copilot_terminal` + `_launch_copilot` in
  `omnigent/runner/native/orchestration.py`; `COPILOT_NATIVE_TERMINAL_ROLE`
- `omnigent/_wrapper_labels.py`: `COPILOT_NATIVE_WRAPPER_VALUE = "copilot-native-ui"`
- Tests: `tests/test_copilot_native_forwarder.py`,
  `tests/inner/test_copilot_native_executor.py`,
  `tests/harnesses/copilot_native/`

## Known limitations (v1)

- **Tool approval stays in-pane.** Copilot gates its tools with its own
  in-terminal prompt, rendered directly in the embedded terminal (like
  goose-/cursor-native). Surfacing those prompts as web elicitation cards is a
  follow-up — `session.permissions_changed` exists on the stream but there is
  no per-call permission request event to key an elicitation on (the
  `elicitation=none` capability row reflects this).
- **No fork history rebuild.** A forked clone launches a fresh copilot session
  (`fork_history=none`); the Omnigent transcript is carried, the TUI-side
  history is not. Synthesizing a resumable `session-state/` dir is possible
  (it is a plain directory of files) but unverified — follow-up.
- **No streaming deltas.** `assistant.message` events are complete per-block
  texts, not token deltas — mirrored bubbles arrive per block
  (`streaming=False`), matching qwen-native.
- **Trust auto-answer is session-scoped.** `wait_for_ready` selects "1. Yes",
  never "remember this folder" — a managed launch must not mutate the user's
  persistent trust config. If the pane layout changes the warm-up degrades to
  "first turn clicks through it" (the executor's `_ensure_ready` applies the
  same path before its first paste).
- **`omnigent copilot` shorthand unchanged** — it still resolves to the SDK
  harness (`harness: copilot`). The TUI wrap is `omnigent run --harness
  copilot-native`.
