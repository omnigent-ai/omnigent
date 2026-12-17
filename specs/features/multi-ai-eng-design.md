---
service: omnigent
created: 2026-12-15
---

# Engineering Design: Huddles (Multi-AI Sessions)

**Status:** Draft (`v1`) · **Service:** `omnigent` · **Flag:** `Feature.HUDDLES` (`OMNIGENT_FEATURES=huddles`, default off)

## 1. Overview

**Huddles** let users run structured multi-agent sessions where several `(harness, model)` agents collaborate, compete, or debate on a single prompt. Every huddle is a regular parent session backed by real participant child sessions—giving each agent its full harness, toolset, streaming transcript, and usage tracking inside a unified UI, with **zero database schema migrations**.

---

## 2. Modes & User Experience

A new **Huddles** row sits in the sidebar between **New session** and **Automations**. Clicking it opens a draft setup page (`/huddles`) that writes nothing to the database until the first prompt is sent. Once started, huddles appear in the normal **Sessions** list (inheriting search, pinning, projects, archiving, and sharing) with participant child sessions **visibly nested underneath** so users can click into any agent's raw session at any time.

| Mode | Roster | Execution & Layout | Workspace | Ends When | Post-Run Action |
|---|---|---|---|---|---|
| **Multi AI Forum** *(default)* | 2 default, `1+` (`1` dissolves to regular session) | Sequential round-robin; unified timeline | Shared | All active agents `[PASS]` in a cycle, max rounds (`10`), or Pause | Follow-up & resume |
| **Competition** | 2 default, `2+` | Parallel lockstep (blind R1, peer review R`k+1`); side-by-side columns | Per-agent subdir `.huddles/<id>/<slug>/` | All active agents `[PASS]` in a round, max rounds (`10`), or Pause | **Pick winner / Continue with agent**, or follow-up |
| **Debate** | Fixed `3` (2 Debaters w/ optional stances + 1 Judge) | Sequential `D1 → D2 → Judge`; unified timeline w/ highlighted Judge & Verdict | Shared | Judge `[VERDICT]`, **Call Verdict**, max rounds (`10`), or Pause | Review Final Verdict, or follow-up |

**Key Interaction Rules:**
- **Clear identity & order:** Agents display `(harness, model)` with auto-indexed names (`Claude Opus #1`, `Codex #1`) that users can customize and reorder.
- **Pause to edit:** Adding, removing, renaming, or reordering agents—or changing stances / max rounds—is blocked while running (`409 Conflict`). Users pause first, edit, then resume.
- **Per-agent pause:** Individual agents (except the last active participant or Debate slots) can be paused or resumed mid-run without stopping the whole huddle.
- **Forum `N → 1` parity:** Reducing a Forum to 1 agent produces a normal standalone session—in draft by calling `POST /v1/sessions` directly, or after creation by promoting the surviving child.

---

## 3. Data Model (Zero Schema Migrations)

Huddles reuse existing `Conversation` and `conversation_items` tables with no new columns, tables, or migrations:

- **Parent huddle:** A standard top-level `Conversation` (with no runner of its own) tagged with server-owned labels (`omnigent.huddle`, `omnigent.huddle.mode`). Live orchestration state is stored under a reserved key inside `session_state`—isolated from `PolicyEngine`, updated atomically, and stripped on fork.
- **Unified timeline:** User prompts and agent turns are stored as normal messages. Agent turns carry an optional `huddle_meta` block (speaker, model, round, kind, child link) that older clients and flag-off views safely ignore.
- **Participant children:** Standard `sub_agent` sessions whose parent is the huddle. Each owns its own runner, transcript, diffs, and usage. Permissions inherit from the parent, while host recovery works independently so any child can be opened or continued on its own.
- **Derived reads & crash recovery:** Status in session lists and active speakers are derived from state rather than duplicated. Reads never mutate the database—if a loop dies or a child is deleted, reads display the reconciled state (`paused` / remaining roster) and the next action persists it.
- **Crash-safe Forum dissolution (`N → 1`):** Promoting the last surviving Forum participant is ordered so any crash is cleanly retryable across split databases:
  1. Mark huddle state `dissolving` (blocks new rounds).
  2. Copy parent permissions, project, and pins to the survivor; strip huddle labels.
  3. Detach the survivor into a standalone top-level session with the huddle's title.
  4. Cascade-delete the parent huddle and removed peers.

---

## 4. How Orchestration Works

The server drives the huddle loop, so rounds keep advancing even if the user closes their browser tab:

```text
[Draft] ─(prompt)─▶ [Running] ─┬─(All [PASS])──────▶ [Converged]      ─┐
                               ├─(Judge [VERDICT])─▶ [Verdict Reached] ├─(edit / follow-up / resume)─▶ [Running]
                               ├─(Max rounds)──────▶ [Max Rounds]     ─┤
                               └─(Pause / Error)───▶ [Paused / Failed]─┘
```

- **Turn dispatch:** Forum and Debate run agents sequentially; Competition runs a round in parallel. Replies are saved as they arrive, so pausing mid-round preserves completed turns and won't re-ask those agents on resume.
- **Incremental context relay:** Each agent keeps its own native session history. Before each turn, the server relays only *new* messages from the user and peers since that agent's last turn.
- **Live streaming & instant pause:** Child stream deltas forward over the parent event stream tagged with agent and round. Clicking **Pause** cancels all active child turns immediately.
- **Framework prompts & signals:** Mode rules, Competition subdirectory write boundaries (sanitized slugs, no path traversal), and `[PASS]` / `[VERDICT]` markers are injected via framework instructions—separate from user agent specs and portable across harnesses. Only explicit standalone `[PASS]` responses count as a pass.

---

## 5. API Surface

All `/v1/huddles` routes are gated by `Feature.HUDDLES`.

| Endpoint | Purpose |
|---|---|
| `POST /v1/huddles` | Create parent + participant sessions and launch Round 1 |
| `GET /v1/sessions/{id}` | Existing session read; includes huddle state and participants |
| `POST /v1/huddles/{id}/messages` | Post a follow-up prompt and start/resume the loop |
| `POST /v1/huddles/{id}/pause` | Cancel active turn(s) and pause the huddle |
| `POST /v1/huddles/{id}/resume` | Resume a paused huddle without a new prompt |
| `PATCH /v1/huddles/{id}/config` | Edit roster, stances, or max rounds (`409` if running); dissolves Forum at `N = 1` |
| `PATCH /v1/huddles/{id}/participants/{pid}` | Pause or resume a single agent (allowed while running) |
| `POST /v1/huddles/{id}/verdict` | *(Debate)* Stop debating and trigger the Judge's Final Verdict |
| `POST /v1/huddles/{id}/winner` | *(Competition)* Record the winner and return its child session ID |

---

## 6. Rollout, Safety & Scope

- **Zero off-path overhead:** With `Feature.HUDDLES` off, no sidebar row, no `/v1/huddles` routes, no extra session queries, and no orchestration loops run.
- **Safe live toggling (`ON → OFF → ON`) & mixed fleets:**
  - Disabling the flag mid-run cancels active turns, saves `paused`, and exits cleanly.
  - Direct single-agent posts to a huddle parent are unconditionally rejected (`409 Conflict`) even when the flag is off; the UI shows existing huddles read-only with links to child sessions.
  - Deleting, archiving, forking, or continuing a child session while the flag is off works cleanly with no orphaned sessions or state corruption.
- **Mid-round failures:** If a participant errors (e.g., auth or rate limit), the error renders inline and the huddle pauses so the user can retry, swap models, or remove that agent.
- **Out of scope for v1:** CLI/TUI workflows, mobile multi-column layout, scheduled huddles, and cross-host participants in one huddle.
