---
service: omnigent
created: 2026-12-12
---

# Huddles — Multi-AI Sessions

## Overview

**Huddles** let a user run structured, multi-agent sessions where several `(harness, model)` agents collaborate, compete, or debate on a single prompt inside Omnigent.

Every huddle is a real Omnigent session backed by real participant child sessions—giving each agent its full harness, model, toolset, streaming transcript, and usage tracking while presenting a unified orchestration experience in the Web UI.

Three modes ship initially:

1. **Multi AI Forum** *(default)* — Agents respond sequentially in a shared discussion loop until they converge or the user pauses.
2. **Competition** — Agents work in parallel in isolated subdirectories, stream side-by-side, inspect each other's previous-round outputs, and iterate until convergence or the user picks a winner.
3. **Debate** — Two or more debaters argue a topic across moderated rounds while a designated Judge steers each round and delivers a final verdict.

---

## Navigation & Entry Flow

### Left Sidebar

- **Huddles** is added as a primary navigation row directly under **New session** and above **Automations**:

```text
+ New session
◎ Huddles
⏱ Automations
```

- Clicking **Huddles** navigates to `/huddles` and opens a **draft setup view** (persisting nothing in the database until the user sends the first prompt, matching how **New session** avoids empty sessions).
- Active and completed huddles live in the regular **Sessions** list in the sidebar alongside normal sessions, inheriting search, archiving, pinning, projects, and sharing.
- **Full structural visibility in the sidebar:** Participant child sessions are **not** hidden or collapsed away under a huddle. They appear visibly nested under their parent Huddle row so users can see the exact session hierarchy and click into any participant's raw session at any time:

```text
◎ API Auth Architecture Review          (Huddle · Forum · Running)
  ├─ Claude Opus #1                     (claude · claude-opus-4-7)
  ├─ Codex #1                           (codex · gpt-5-codex)
  └─ Claude Opus #2                     (claude · claude-opus-4-7)
```

### Huddles Setup Landing Page (`/huddles`)

The layout follows the **Automations** landing page aesthetic (clean header + selectable tile grid), tailored for immediately launching a huddle:

1. **Mode Tiles (`N = 3` initially):** Displayed as selectable cards at the top of the page. **Tile 1 ("Multi AI Forum")** is selected by default.
   - **Tile 1 — Multi AI Forum:** Sequential round-robin discussion among collaborators.
   - **Tile 2 — Competition:** Parallel side-by-side solutions with cross-round review and winner selection.
   - **Tile 3 — Debate:** Structured 2-debater + 1-judge moderated debate with a final verdict.
2. **Host & Workspace Picker:** Uses the same host / workspace / git worktree controls as **New session**.
3. **Participant Roster Builder:** Displays the configured agents for the selected mode (details per mode below), with no round-limit setting: every huddle runs under an internal limit of `100` rounds per run (`max_rounds`), a backstop against a run that never converges. The limit stays configurable per huddle through the API.
4. **Prompt Composer:** Submitting the initial prompt creates the parent Huddle session + participant child sessions and transitions directly to the live Huddle view (`/sessions/:id`).

---

## Agent Roster, Naming, and Editing Rules

These rules apply across all three modes (with mode-specific constraints noted below):

- **Clear `(harness, model)` identity:** Every participant card/header clearly displays its harness and model, matching the clarity of a regular session header.
- **Default pre-fill:** New huddles pre-populate from the user's available configured harnesses/models (preferring distinct harnesses when available; otherwise repeating the default harness/model).
- **Descriptive, indexed naming:** Every agent automatically receives a descriptive, indexed name so identical models are unambiguous (e.g., `Claude Opus #1`, `Claude Opus #2`, `Codex #1`).
- **Custom names:** Users can rename any participant to a custom label (e.g., `Security Reviewer`, `Architect`, `Pro`, `Con`). Uniqueness is enforced within the huddle.
- **Ordering:** Users can reorder participants (drag handle or up/down controls).
  - In **Forum**, order determines the round-robin speaking order.
  - In **Competition**, order determines the left-to-right column order.
  - In **Debate**, order sets the debaters' speaking order (Debater 1 speaks first), with the Judge slot fixed in its role.
- **Per-agent menu:** Each agent's chip in the huddle header carries a small menu to **pause / resume**, **rename**, or **remove** that agent.
  - A paused agent sits out the rounds (it is not asked, not listed as a peer, and not counted for convergence) and keeps its session and place; resumed, it joins at the next round. Pausing works while the huddle runs: an agent paused mid-turn has that turn cancelled and the round goes on without it. The last agent still taking part cannot be paused. In a Debate the Judge cannot be paused or removed, and a debater can be only while more than two remain.
  - Rename and remove are roster edits and follow the pause-to-edit invariant below.
- **Pause-to-edit invariant:** While a huddle is actively **running**, users **cannot** add, remove, rename, or reorder agents. The user must click **Pause** first; once paused, roster edits are unlocked before resuming.

---

## Mode Specifications

### Mode 1: Multi AI Forum

**Purpose:** Collaborative multi-agent discussion and problem solving in a shared workspace.

| Aspect | Behavior |
|---|---|
| Default roster | **2** `(harness, model)` agents |
| Roster sizing | Click **`+`** to add more agents; remove/rename/reorder while in draft or paused. Removing down to **1** agent dissolves the Forum into a standard single-agent session (100% identical in data model and behavior) |
| Workspace | All agents share the **same workspace directory** as collaborators |
| Turn cadence | Sequential round-robin: `Agent 1 → Agent 2 → … → Agent N → next round` |
| Layout | One conversation, read like a mail thread. Each agent has its own colour (a left rail, its name, a dot) and its custom name and `(harness, model)` label on every reply. Earlier rounds fold to a header (`Round 1 · 3 replies`) and earlier replies to one line (who, and the first words), leaving the newest reply and any turn being written open. A round that has only just started does not fold the reply before it. What the user opens or folds by hand stays that way |

#### Loop & Termination
1. The user sends an opening prompt.
2. Each agent speaks in configured order, receiving the user's prompt and all prior forum messages (attributed by agent name) since its last turn.
3. **Structured convergence signal (`[PASS]`):** Framework-owned instructions tell each agent that if it has nothing substantive to add, it should respond with the structured `[PASS]` marker.
   - A `[PASS]` turn is rendered as a compact, subdued event (e.g., *"Claude Opus #2 passed — nothing to add"*) rather than a full message bubble.
   - When **every** active agent emits `[PASS]` in a consecutive full cycle, the forum automatically terminates with status **Converged**.
4. **Max rounds:** An internal limit of **100** rounds per run (not shown in setup; configurable through the API). Reaching `max_rounds` pauses/completes the loop cleanly with a clear banner.
5. **Pause & Resume:**
   - Clicking **Pause** immediately cancels the currently streaming turn and transitions the huddle to **Paused**.
   - While **Paused** (or after **Converged** / **Max rounds**), the user can edit the roster/settings and/or type a follow-up message in the composer to restart the forum loop.
6. **Reducing to 1 Agent (`N = 1` Parity):**
   - **In draft setup:** If the user removes agents until only **1** remains and submits, the UI bypasses `/v1/huddles` and creates a normal session via `POST /v1/sessions`.
   - **In a paused/concluded Forum:** If the user removes agents until only **1** participant remains, the server atomically promotes that surviving child session into a standalone regular session, deletes the parent huddle wrapper and removed peers' child sessions, and redirects the UI to the surviving regular session. From that point on, it is 100% identical in data model and behavior to a regular session (direct runner execution, zero huddle labels, no `[PASS]` protocol).

---

### Mode 2: Competition

**Purpose:** Independent parallel attempts compared side-by-side, iteratively refined by reviewing competitors' previous-round outputs.

| Aspect | Behavior |
|---|---|
| Default roster | **2** `(harness, model)` agents |
| Roster sizing | Click **`+`** to add **3+** competitors (each adds a side-by-side column); edit/reorder while in draft or paused |
| Workspace | Each agent works in its **own subdirectory** at `<workspace>/.huddles/<short-id>/<agent-slug>/` (identical whether targeting a regular local workspace directory or a git worktree), scoping file writes to its subdirectory while allowing reads from the parent workspace so parallel runs never collide |
| Turn cadence | Parallel lockstep rounds: all agents run **simultaneously** in round `k` |
| Layout | Multi-column side-by-side grid (column order matches roster order), scrolling horizontally if many competitors are added |

#### Iteration Flow
1. **Round 1 (Blind):** User submits a prompt. All competitors receive the prompt simultaneously and stream their responses side-by-side in parallel, blind to each other's Round 1 work.
2. **Round `k + 1` (Cross-Pollination):** Once all competitors finish Round `k`, each agent is automatically provided with every other competitor's Round `k` response (and subdirectory reference, if applicable), then all agents execute Round `k + 1` in parallel.
3. **Convergence & Pause:**
   - Uses the same structured `[PASS]` signal (when all competitors pass in the same round, the competition converges) and the internal **Max rounds** limit (`100`).
   - Clicking **Pause** immediately cancels all currently streaming turns across columns.
   - While paused or concluded, the user can edit the roster/order or send a follow-up prompt to kick off another iteration.
4. **Pick Winner / Continue with This Agent:**
   - At the end of a competition (or whenever paused after at least one round), each competitor column exposes a **"Pick winner" / "Continue with this agent"** action.
   - Selecting a winner marks that participant as the huddle's chosen winner (recorded on the parent huddle) and lets the user seamlessly jump into that participant's standalone child session to continue working directly with it.

---

### Mode 3: Debate

**Purpose:** Adversarial exploration of a topic with structured moderation and a clear verdict.

| Aspect | Behavior |
|---|---|
| Roster | **2 or more Debaters + 1 designated Judge:** starts with 2 Debaters; `+` adds a Debater (never a second Judge), and Debaters can be removed down to 2. Users pick `(harness, model)` and custom names for each slot |
| Optional stances | Before starting, each Debater slot has an optional **Stance / Position** text input (e.g., *"Argue for monolith"*, *"Argue for microservices"*). If left blank, debaters adopt opposing sides based on the user's topic |
| Workspace | All 3 agents share the **same workspace directory** as collaborators |
| Turn cadence | **Moderator + Final Verdict:** `Debater 1 → Debater 2 → … → Judge (brief round commentary/direction) → repeat` |
| Layout | One thread per round, never folded. The debaters' replies sit one step in under the prompt, each with its own colour, optional stance badge and `(harness, model)` label; the **Judge** comes back out to the margin to close the round, with a distinct treatment (accent border/header, Judge badge) and an unmistakable **Final Verdict** card |

#### Round Cadence & Verdict
1. The user submits the debate topic (and optional stances).
2. In each round:
   - **Debater 1** presents their argument / rebuttal.
   - **Debater 2** responds and counters; any further debaters follow in order.
   - **Judge** posts brief round commentary/direction—or signals that the debate is ready to conclude by issuing a structured `[VERDICT]` marker alongside the final ruling.
3. **Termination triggers:**
   - The Judge declares the debate concluded (`[VERDICT]`).
   - **Max rounds** is reached (internal limit, `100`): triggers one final Judge verdict turn automatically.
   - User clicks **"Call Verdict"**: stops further debating rounds (canceling any active debater stream) and immediately prompts the Judge to deliver the Final Verdict.
   - User clicks **Pause**: cancels the active turn immediately; while paused, the user can adjust names/models/stances or post a follow-up prompt to continue.

---

## Mode Comparison Summary

| Capability | Multi AI Forum | Competition | Debate |
|---|---|---|---|
| Default / Allowed Agents | 2 default, `1+` (`+` to add; `1` dissolves to a regular session) | 2 default, `2+` (`+` to add) | 3 default, `2+` Debaters (`+` to add) + exactly 1 Judge |
| Execution Pattern | Sequential round-robin | Parallel per round | Sequential: D1 → D2 → Judge |
| Workspace Strategy | Shared workspace | Dedicated subdir per agent under worktree | Shared workspace |
| Layout | Conversation with folding rounds and replies | Side-by-side columns | Thread per round, Judge at the margin |
| Optional Stance Input | No | No | Yes (per Debater) |
| Primary Termination | All `[PASS]`, max rounds, Pause | All `[PASS]`, max rounds, Pause | Judge `[VERDICT]`, Call Verdict, max rounds, Pause |
| Post-Run Action | Follow-up & resume | Pick winner / Continue with agent, or follow-up | Review Final Verdict, or follow-up |

---

## Data Model & Session Compatibility

A core design goal is **100% compatibility with existing Omnigent sessions and zero database schema migrations** (no new SQL tables, columns, indexes, or Alembic migrations).

### Parent Huddle Session
- Stored as a standard `Conversation` row (`kind = "default"`, `parent_conversation_id = None`, `root_conversation_id = id`).
- Bound to a real `agent_id` (e.g., the primary participant's agent spec or default built-in agent) so it satisfies `GET /v1/sessions`'s `has_agent_id=True` filter and works seamlessly with search, projects, pinning, archiving, and sharing.
- Stores the huddle's `host_id`, canonicalized `workspace`, and `git_branch` (when a worktree is created), with `runner_id = None` (the parent never spawns its own runner; each participant child owns its own runner).
- Tagged with protected server-owned labels in `omnigent/stores/conversation_store/__init__.py` (non-client-writable and listed in `_FORK_ONLY_DROPPED_LABEL_KEYS`):
  - `omnigent.huddle = "1"`
  - `omnigent.huddle.mode = "forum" | "competition" | "debate"`
- The huddle's status has one home, the state below. Session lists fill a derived `omnigent.huddle.status` value into each parent row's `labels` from that state (a `running` huddle whose loop stopped renewing its claim is shown as `paused`); it is never stored as a label.
- Orchestration metadata and live loop state are persisted inside `omnigent_conversation_metadata.session_state` under a **reserved internal key** (`_HUDDLE_STATE_KEY = "_omnigent_huddle_state_v1"`), following the exact isolation pattern used by `_SESSION_TODOS_STATE_KEY` / `set_session_todos`:
  - `_decode_session_state` strips `_HUDDLE_STATE_KEY` before returning policy `session_state`, so `PolicyEngine` (including child cost-approval writes to `root_conversation_id`) can never see or clobber huddle state.
  - `set_session_state` and `set_session_todos` preserve `_HUDDLE_STATE_KEY` atomically under `SELECT ... FOR UPDATE`.
  - A dedicated `ConversationStore.set_huddle_state(conversation_id, huddle_state)` method updates only `_HUDDLE_STATE_KEY` under `SELECT ... FOR UPDATE`.
  - `_HUDDLE_STATE_KEY` is never copied on session fork.

```json
{
  "version": 1,
  "mode": "forum",
  "status": "idle | running | paused | converged | verdict_reached | max_rounds_reached | failed | dissolving",
  "max_rounds": 100,
  "current_round": 2,
  "pending_participant_ids": ["p_1"],
  "winner_participant_id": null,
  "survivor_session_id": null,
  "last_error": null,
  "participants": [
    {
      "id": "p_1",
      "child_session_id": "conv_...",
      "display_name": "Claude Opus #1",
      "harness": "claude-native",
      "model": "claude-opus-4-7",
      "order": 0,
      "role": "participant",
      "stance": null,
      "workspace_subdir": null,
      "active": true,
      "paused": false,
      "passed": false,
      "last_relayed_item_position": 4
    }
  ]
}
```

- **One home per fact:**
  - Who is speaking is derived from `pending_participant_ids` (every pending competitor in Competition, the first pending speaker otherwise); there is no separate active-turn record.
  - `passed` is whether the participant's latest turn in this run was a `[PASS]`; it serves both modes' convergence rules.
  - A participant whose session was deleted is dropped from `participants`; its turns stay on the timeline, which carries its name and model.
  - Whether a participant is blocked on a user approval is held in server memory and sent with the state view, not stored.
- **Reads never write:** a snapshot shows a dead loop as `paused` and leaves out deleted participants; the next action on the huddle stores both.
- **Versioning:** fields a binary does not know are kept when it rewrites the state. A state whose `version` is higher than the binary supports is neither shown nor overwritten; the huddle is read-only there.
- **Creation order:** the parent is created, then its state (with the roster, before any participant session exists), then its huddle labels. A create that dies part-way leaves either a plain session or a huddle whose next run creates the sessions still missing, reusing any already made.

### Parent Huddle Timeline Items (`conversation_items`)
- User prompts are stored as standard `type="message"`, `MessageData(role="user", content=..., user_authored=True)` items.
- Participant responses, `[PASS]` notices, Judge commentary, Final Verdicts, and inline participant errors are stored as standard `type="message"`, `MessageData(role="assistant", ...)` items carrying an optional, additive `huddle_meta` field (omitted via `exclude_if=lambda value: value is None` for all non-huddle messages):

```json
{
  "participant_id": "p_1",
  "display_name": "Claude Opus #1",
  "harness": "claude-native",
  "model": "claude-opus-4-7",
  "role": "participant | debater | judge",
  "stance": null,
  "round": 2,
  "kind": "response | pass | judge_note | verdict | error",
  "child_session_id": "conv_...",
  "child_item_id": "item_..."
}
```

- Using an optional field on `MessageData` (whose Pydantic config uses default `extra="ignore"`) keeps search, export, title synthesis, sharing, and older-binary deserialization 100% compatible. `[PASS]` items store readable fallback text (`"[PASS]"`) in `content` so transcripts stay legible even in flag-off or older clients.

### Participant Child Sessions
- Each participant is a real Omnigent harness session created with:
  - `parent_conversation_id = <huddle_session_id>`
  - `root_conversation_id = <huddle_session_id>`
  - `kind = "sub_agent"` (set automatically by `sqlalchemy_store.py` when `parent_conversation_id` is present)
  - `sub_agent_name = None` (binds to its own harness/agent spec rather than looking up a sub-agent inside a parent spec)
  - `agent_id` bound to the participant's agent, with `harness_override = participant.harness` and `model_override = participant.model`
  - `title = participant.display_name` (unique within the parent via existing `(parent_conversation_id, title)` enforcement; kept in sync on rename while paused; auto-titling already skips `parent_conversation_id != None`)
  - `host_id = <huddle_host_id>` (each child routes to its own independent runner via `routing_host_session` returning `conv` whenever `conv.host_id is not None`)
  - `workspace`:
    - **Forum / Debate:** same resolved workspace path as the parent huddle.
    - **Competition:** `<workspace>/.huddles/<short-id>/<sanitized-participant-slug>` (identical for both regular local workspaces and git worktrees; created on the host via the existing `HostCreateDirFrame` / `host.create_dir` RPC before launching the child runner, with framework instructions scoping writes to the agent's subdirectory while allowing reads from the parent workspace).
  - Protected server-owned labels (also in `_FORK_ONLY_DROPPED_LABEL_KEYS`):
    - `omnigent.huddle.parent_id = <huddle_session_id>` (the participant's id and role live only in the parent's state)
- **Permissions, Recovery, & Lifecycle:**
  - `omnigent/server/permissions.py` delegates access checks on `parent_conversation_id != None` to the parent huddle automatically.
  - `omnigent/server/host_session_recovery.py` exempts huddle participant children (keyed off the persisted `omnigent.huddle.parent_id` label, independent of the feature flag) so each participant can wake/recover its own host runner independently—even if opened directly or continued after a competition while the flag is off.
  - Deleting the parent huddle cascades cleanly to all descendant child sessions via existing `ConversationStore.delete_conversation` subtree deletion (no orphaned children).
  - Each child session retains its own full harness transcript, tool calls, diffs, and token/cost usage; the parent huddle aggregates total usage across its participants.

### Sidebar Listing Contract
- Normal sub-agent child sessions stay hidden from the top-level sidebar list unless explicitly inspected.
- `GET /v1/sessions` accepts an opt-in `expand_huddles: bool = False` parameter (mirroring `expand_families=True`) honored only when `Feature.HUDDLES` is enabled. Because `routes_core.py` already calls `list_child_conversation_ids_by_parent(conv_ids)` for each page, expanding huddle children only hydrates child rows for sessions carrying `omnigent.huddle == "1"`—zero extra queries when no huddles exist or when the flag is off.
- **Huddle child sessions are folded under their parent Huddle row** in the sidebar by default, so a list of huddles stays short. Each Huddle row has an expand toggle that shows that huddle's children beneath it (ordered by `participant.order`); the choice is per huddle and remembered in the browser. Clicking a child row opens that participant's full native session view, with a breadcrumb back to the parent Huddle.

### Forum Dissolution (`N ≥ 2 → 1`) — Crash-Safe Promotion to Regular Session
When a paused/concluded Forum is edited down to **1** remaining participant (`C_last`), the server promotes `C_last` into a standalone regular session and deletes the parent huddle wrapper (`P`) and removed peers' child sessions. The sequence is ordered so it is crash-safe and idempotent across both single-database and split-database (AP DB + Metadata DB) deployments:

0. **Claim:** under the state's row lock, and only if the state is unchanged since the edit was read, set `status = "dissolving"` and `survivor_session_id = C_last`. No round can start on a dissolving huddle, and saving its agents again repeats the steps below, each of which is safe to repeat, so an interrupted dissolution is finished rather than left behind.
1. **Permissions & Metadata Prep (before detaching `C_last` from `P`):**
   - Copy all explicit permission grants from `P` to `C_last` via `permission_store.grant_if_absent` (ensuring zero window where `C_last` loses access once `parent_conversation_id` becomes `None`).
   - In a Metadata DB write transaction (`promote_huddle_survivor_metadata`):
     - Set `C_last`'s `kind = "default"` (DB int `1`).
     - Copy `P`'s `project_id` and per-user `omnigent.pinned.*` labels to `C_last` (when not already set).
     - Delete all `omnigent.huddle.*` labels from `C_last`.
     - `C_last` keeps its existing `host_id`, `workspace`, `git_branch`, `runner_id`, `external_session_id`, `harness_override`, `model_override`, `session_usage`, `session_todos`, `inference_snapshot`, and `terminal_launch_args`.
2. **AP DB Detach (`promote_huddle_survivor_conversation`):**
   - In an AP DB write transaction:
     - Set `C_last.parent_conversation_id = None`, `C_last.root_conversation_id = C_last.id`, and carry over `P.title` (when non-empty) so the session keeps its conversation title instead of a raw agent index.
     - Collect any sub-agent descendants that `C_last` itself spawned and rewrite their `root_conversation_id = C_last.id`.
   - Once Step 2 commits, `C_last` (and its subtree) is completely detached from `P`.
3. **Delete Parent `P` and Removed Peers:**
   - Call the existing `ConversationStore.delete_conversation(P.id)`. Because `C_last` is already detached, subtree deletion cleanly removes `P` plus every remaining peer child (`C_other...`), all of `P`'s items, labels, `_HUDDLE_STATE_KEY`, comments, policies, permissions, and journals — leaving `C_last` untouched.
   - *Crash safety:* A crash between Steps 1 and 2 leaves `C_last` attached to `P` so the user can retry idempotently; a crash between Steps 2 and 3 leaves `C_last` as an already-valid standalone regular session while `P` has zero active participants left and can be deleted cleanly.
4. **Resulting State of `C_last` (100% Parity Check):**
   - **DB rows:** Exactly 1 top-level conversation row (`kind="default"`, `parent_conversation_id=None`, `root_conversation_id=C_last.id`); 0 huddle wrapper rows; 0 leftover peer rows.
   - **Labels & state:** Zero `omnigent.huddle*` labels, zero `_HUDDLE_STATE_KEY`, zero `huddle_meta` on future items; full explicit grants, project, pin, and title preserved.
   - **Runtime behavior:** Direct `POST /v1/sessions/{C_last.id}/events` execution on `C_last`'s own runner, standard `ChatPage`, standard host recovery, and no Forum `[PASS]` framework instruction on subsequent turns (because `omnigent.huddle.parent_id` was removed). Its native history already includes prior relayed peer messages as ordinary context.

---

## Orchestration Architecture

### Server-Driven Loop
The Omnigent server owns the huddle state machine and loop driver (no browser tab required to keep rounds advancing once started):

```text
  [Draft] --(Submit first prompt)--> [Running]
                                        |
        +---------------+---------------+---------------+
        |               |               |               |
  (All [PASS])    (Judge [VERDICT]) (Max rounds)   (User Pause)
        v               v               v               v
  [Converged]    [Verdict Reached] [Max Rounds]     [Paused]
        |               |               |               |
        +---------------+---------------+---------------+
                        |
        (User edits roster/settings while paused,
         and/or sends follow-up prompt or resumes)
                        v
                    [Running]
```

1. **Dispatch:** For each step in a round, the orchestrator dispatches a turn to the target child session(s)—sequentially for Forum/Debate, or concurrently via `asyncio.gather` for Competition—using the existing session turn dispatch pipeline. Each turn is recorded as it lands (a Competition round paused part-way keeps the turns already finished), and a participant whose reply for the round is already on the timeline is not asked again.
2. **Context Relay:** Before dispatching a child's turn, the orchestrator composes a concise digest of what happened since that child's last turn (the user's message and/or attributed responses from the other participants). Each child keeps its own native conversation memory across rounds, so only *new* messages from the user and other participants need to be relayed.
3. **Live Streaming:** Streaming deltas from active child session(s) are forwarded over the parent huddle's existing event stream tagged with `participant_id` and `round`, enabling live streaming in both the unified timeline (Forum/Debate) and parallel columns (Competition).
4. **Immediate Pause / Cancel:** Clicking **Pause** invokes the existing cancel/interrupt path on all currently active child sessions immediately, persists `status = "paused"`, and halts further scheduling.
5. **Framework-Owned Instructions:** Mode rules, collaborator/competitor/debate framing, workspace subdirectory boundaries (Competition), and the `[PASS]` / `[VERDICT]` output protocols are injected as additive **framework-owned instructions** via `omnigent/runtime/prompt.py`—kept strictly separate from user-authored agent specs and portable across all harnesses.

### Protocol Parsing (`[PASS]` and `[VERDICT]`)
- **`[PASS]` (Forum & Competition):** Matched case-insensitively when an agent's final response is solely `[PASS]` (or starts/ends cleanly with the standalone token `[PASS]` per the framework instruction).
  - Forum terminates once every active participant's latest turn is a pass, i.e. a full cycle of passes with no intervening non-pass turn.
  - Competition tracks per-round passes: termination occurs when every active competitor returns `[PASS]` in the same round.
- **`[VERDICT]` (Debate — Judge only):** When the Judge includes `[VERDICT]` in its response (or when triggered by **Call Verdict** / reaching `max_rounds`), the orchestrator extracts the verdict message, marks it as the Final Verdict in the timeline, and transitions the huddle to `verdict_reached`.

---

## API Surface (Draft)

All endpoints live under `/v1/huddles` (or `/v1/sessions/{id}/huddle`) and are gated by the feature flag:

| Endpoint | Purpose |
|---|---|
| `POST /v1/huddles` | Create a parent huddle session + initial participant child sessions and kick off Round 1 with the user's opening prompt |
| `GET /v1/sessions/{id}` | Existing session fetch returns `huddle` state (from `session_state`) and participant summaries |
| `POST /v1/huddles/{id}/messages` | Post a user follow-up message (when paused/concluded) and start/resume the loop |
| `POST /v1/huddles/{id}/pause` | Immediately cancel active participant turn(s) and transition huddle to `paused` |
| `POST /v1/huddles/{id}/resume` | Resume a paused huddle from the next scheduled turn without requiring a new user message |
| `PATCH /v1/huddles/{id}/config` | Update roster (add/remove/rename/reorder participants), stances (Debate), or `max_rounds` — rejected with `409 Conflict` unless huddle is `paused` or concluded. For a Forum reduced to 1 participant, executes dissolve-to-survivor and returns `{ dissolved: true, session_id }` |
| `PATCH /v1/huddles/{id}/participants/{participant_id}` | Pause or resume one agent (`{ "paused": true \| false }`); allowed while the huddle is running |
| `POST /v1/huddles/{id}/verdict` | **Debate only:** Cancel any active debater turn and immediately trigger the Judge's Final Verdict |
| `POST /v1/huddles/{id}/winner` | **Competition only:** Record `winner_participant_id` and return the winning child session ID to continue in |

---

## Edge Cases & Guardrails

- **Participant failure mid-round:** If one participant's runner crashes or errors (e.g., auth/rate-limit error), surface the error inline on that participant's turn/column, pause the huddle cleanly (`status = "paused"` or `"failed"` with actionable message), and allow the user to retry, swap model/harness, or remove that participant before resuming.
- **Adding a participant while paused:** When a new participant is added to a paused Forum or Competition, it gets a newly created child session (and its own subdirectory in Competition) and receives a summary of the huddle's history on its first active turn.
- **Removing a participant while paused:** Removes the participant from future rounds while preserving its already-posted turns in the parent timeline (and keeping its child session inspectable unless the user deletes it).
- **Empty/whitespace `[PASS]` edge cases:** Only treat a response as a pass when the agent explicitly emits the `[PASS]` signal without substantive new content, so accidental mentions of the word "pass" in prose never prematurely stop a huddle.
- **Worktree & subdirectory safety (Competition):** Sanitize participant slugs (`a-z0-9-_`), ensure uniqueness per huddle, and reject path traversal so subdirectories stay strictly inside the huddle's worktree.

---

## Rollout, Feature Flag, and Scope

- **Feature Flag:** Gated behind a default-off release flag `Feature.HUDDLES` (`OMNIGENT_FEATURES=huddles`) following the repository's feature-flag rules:
  - Live on/off without restart; evaluated at request/route boundaries.
  - Zero overhead when off: no sidebar row, no extra queries, no background orchestration loops.
  - Safe in mixed-fleet deployments (older servers treat huddle sessions as normal conversations with child sessions).
- **v1 Scope:** Server orchestration + Web UI (`/huddles`, sidebar integration, live Forum / Competition / Debate views).
- **Out of Scope for v1:** CLI/TUI huddle workflows, mobile-specific multi-column Competition layout (mobile can stack or tab columns in a follow-up), scheduled/automated huddles, and cross-host participants within a single huddle.

---

## Feature-Flag Toggle (`ON → OFF → ON`) & Mixed-Fleet Consistency

Toggling `Feature.HUDDLES` on, creating/running huddles, disabling the flag (live or across restarts/rollbacks), and re-enabling it later must never corrupt data, orphan child sessions, or wedge a huddle:

| Scenario | Safeguard & Consistency Guarantee |
|---|---|
| **Policy engine writes to `session_state`** | Huddle state lives under reserved `_HUDDLE_STATE_KEY = "_omnigent_huddle_state_v1"` (isolated identically to `session_todos`), stripped by `_decode_session_state` and preserved atomically under `SELECT ... FOR UPDATE` by `set_session_state` / `set_session_todos`. Child cost-approval writes to `root_conversation_id` can never clobber huddle state while ON or OFF. |
| **User tries to send a normal message to a huddle parent while OFF** | `POST /v1/sessions/{id}/events` unconditionally checks `conv.labels.get("omnigent.huddle") == "1"` (zero extra DB I/O—labels are already loaded) and rejects direct single-agent dispatch with `409 Conflict`. While OFF, the Web UI renders existing huddle parents read-only with a banner and links to participant child sessions. |
| **Flag flipped OFF live during a running huddle** | `HuddleCoordinator` checks `feature_flags.enabled(Feature.HUDDLES)` before every turn dispatch and on live flag changes. When turned off, it cancels active participant turns immediately, persists `status = "paused"` in `_HUDDLE_STATE_KEY`, and exits cleanly. |
| **Crash / abrupt disable leaves stale `status = "running"`** | When re-enabled and read/resumed, any huddle whose persisted `status == "running"` has no live loop (its claim is no longer renewed) is shown as `paused`, and the next action on it stores that, so it is never locked out of edits or resumption. |
| **Deserializing huddle messages while OFF or on older binaries** | `MessageData` uses Pydantic's default `extra="ignore"`, so `huddle_meta` is safely ignored by flag-off views and older binaries without `ValidationError`. `[PASS]` items carry readable `"[PASS]"` fallback text in `content`. |
| **Deleting a parent huddle while OFF** | `ConversationStore.delete_conversation` already collects and deletes the entire `parent_conversation_id` subtree (items, labels, comments, policies, permissions, metadata, journals) — zero orphaned children. |
| **Deleting a participant child while OFF, then re-enabling** | On load/resume after re-enable, `participants` are reconciled against `list_child_conversation_ids_by_parent`; a participant whose child was deleted is left out of the view and dropped from the roster by the next action, while its historical turns stay in the parent timeline. |
| **Continuing a participant child (e.g., Competition winner) while OFF** | Permissions delegate through `parent_conversation_id` regardless of flag; `host_session_recovery.py` exempts `omnigent.huddle.parent_id` unconditionally. Because `last_relayed_item_position` tracks parent timeline positions only, child-local turns while OFF never cause relay drift when the huddle is resumed later. |
| **Archiving or forking while OFF** | Archiving/unarchiving affects parent cleanly without exposing `kind="sub_agent"` children at top-level. Forking drops all `omnigent.huddle*` labels (via `_FORK_ONLY_DROPPED_LABEL_KEYS`) and omits `_HUDDLE_STATE_KEY`, producing a clean standalone session. |
| **Dissolved Forum (`N = 1`) after toggling flag OFF** | Dissolution already promoted the survivor to a standalone `kind="default"` session with zero `omnigent.huddle*` labels, zero `_HUDDLE_STATE_KEY`, explicit grants, and deleted `P` + removed peers. | Completely indistinguishable from a session created while `Feature.HUDDLES` was always off — continues working identically across `OFF → ON → OFF`. |
| **Competition subdirectories on disk** | Plain directories under the workspace/worktree; untouched while OFF and reused seamlessly via persisted `workspace_subdir` when re-enabled. |

---

## Implementation Plan

1. **Phase 1 — Feature Flag, Domain Models, & Store Wiring (+ Unit Tests):** Add `Feature.HUDDLES`, `omnigent/entities/huddle.py`, optional `huddle_meta` on `MessageData`, protected `omnigent.huddle*` labels (in `_FORK_ONLY_DROPPED_LABEL_KEYS`), reserved `_HUDDLE_STATE_KEY` + atomic `set_huddle_state` in `ConversationStore`, crash-safe dissolve-to-survivor store primitives (`promote_huddle_survivor_metadata` + `promote_huddle_survivor_conversation`), unconditional huddle-parent guard on `POST /v1/sessions/{id}/events`, `host_session_recovery.py` exemption for huddle children, and `expand_huddles` on `GET /v1/sessions`. Include unit tests for entity validation, `_HUDDLE_STATE_KEY` isolation against `PolicyEngine` writes, fork label/state stripping, dissolve-to-survivor store parity, and flag-off behavior.
2. **Phase 2 — Framework Instructions & Protocol Parser (+ Unit Tests):** Add `omnigent/server/huddles/protocol.py` for mode-specific framework instructions (composed via `omnigent/runtime/prompt.py`), strict `[PASS]` / `[VERDICT]` parsers, and incremental context-relay formatting. Include unit tests for `[PASS]` / `[VERDICT]` edge cases, Competition subdirectory scoping instructions, and incremental relay digests.
3. **Phase 3 — Server Orchestrator & `/v1/huddles` API (+ Unit Tests):** Build `HuddleCoordinator` (`omnigent/server/huddles/orchestrator.py`) driving Forum (sequential), Competition (parallel via `asyncio.gather` + `host.create_dir` subdirectories), and Debate (`D1 → D2 → Judge` + `Call Verdict`), with live streaming relay, immediate Pause cancel, live flag-off shutdown, Forum `N → 1` dissolution in `PATCH /v1/huddles/{id}/config`, and `/v1/huddles` routes (`omnigent/server/routes/huddles.py`). Include unit tests for all three orchestrator state machines, `409` edit-while-running enforcement, immediate pause cancellation, mid-round error handling, and route validation.
4. **Phase 4 — Web UI Navigation, Setup Page, & Sidebar Hierarchy (+ Unit Tests):** Add `Huddles` row between `New session` and `Automations`, expanded huddle child rows in `Sidebar.tsx`, `/huddles` setup page (`HuddlesPage.tsx`) with 3 tiles + `HuddleRosterEditor` (draft Forum with 1 agent submits directly to `POST /v1/sessions`), and child-session back-breadcrumb. Include frontend unit/component tests for sidebar placement, expanded child rows, tile switching, auto-indexed naming, roster editing, and draft `N = 1` routing.
5. **Phase 5 — Web UI Live Huddle Views (+ Unit Tests):** Build `HuddleSessionView` inside `ChatPage` covering the shared header/pause-to-edit controls (with redirect to survivor session on Forum `N → 1` dissolution), Forum timeline, Competition multi-column grid + **Pick winner / Continue with this agent**, Debate unified timeline with highlighted Judge / Final Verdict cards, and read-only fallback banner when the flag is off. Include frontend unit/component tests for each mode view, pause-to-edit locking, `[PASS]` rendering, Judge/Verdict distinction, and flag-off read-only rendering.
6. **Phase 6 — Integration Tests & Hardening:** Add end-to-end integration tests exercising the full server + store + API lifecycle across all three modes, `disabled → enabled → disabled → re-enabled` flag toggles (live mid-run shutdown, stale-running reconciliation, deleted-child reconciliation, parent cascade delete, fork isolation, continuing a child session while off), and `N = 1` Forum parity (draft + active dissolution under single-DB and split-DB semantics), plus pre-commit / lint verification.

---

## Acceptance Criteria

1. **Navigation & Entry:** With `huddles` enabled, **Huddles** appears in the left sidebar directly below **New session** and above **Automations**. Clicking it opens the setup page with 3 tiles (**Multi AI Forum**, **Competition**, **Debate**) and Tile 1 selected by default.
2. **Session Compatibility & Visibility:** Starting a huddle creates a parent session listed in regular **Sessions** plus one real harness child session per participant. Child sessions are listed beneath the parent huddle in the sidebar once the user expands it (folded by default) and can be opened directly.
3. **Roster Controls:** Users see clear `(harness, model)` labels, auto-indexed names for duplicate models, custom naming, `+` to add agents (Forum & Competition), and ordering controls. There is no round-limit control; runs stop at the internal `max_rounds` limit (`100`). Structural edits are blocked while running and unlocked once paused.
4. **Multi AI Forum:** Agents respond sequentially in a shared workspace, stream into a unified timeline, stop automatically when all agents emit `[PASS]` in a full cycle or `max_rounds` is hit, cancel immediately on **Pause**, and resume when the user sends a follow-up prompt.
5. **Competition:** Agents execute in parallel per round in separate subdirectories under the worktree, stream side-by-side (3+ columns supported), receive all peers' prior-round responses at round `k + 1`, obey `[PASS]` / `max_rounds` / **Pause**, and support **Pick winner / Continue with this agent**.
6. **Debate:** 2 or more Debaters with optional stances + 1 Judge run `Debater 1 → Debater 2 → … → Judge` in a unified timeline where Judge messages and the Final Verdict are unmistakably distinguished; concludes on Judge `[VERDICT]`, **Call Verdict**, or `max_rounds`.
7. **Flag-Off Safety:** With `huddles` disabled, the sidebar row and `/huddles` routes are unavailable and normal sessions incur zero behavioral or performance change.
8. **Disabled → Enabled → Disabled Consistency:** Starting with `huddles` disabled, enabling it, creating/running/pausing/dissolving huddles, disabling `huddles` live or across restarts (including deleting/archiving/forking huddles or continuing child sessions while off), and optionally re-enabling it produces zero data corruption, zero orphaned child sessions, and zero wedged huddle states.
9. **Forum `N = 1` Regular-Session Parity:** Removing all but one agent from a Forum—either in draft setup or after pausing an active Forum—produces a standalone regular session (`kind="default"`, `parent_conversation_id=None`, `root_conversation_id=id`, zero `omnigent.huddle*` labels, zero `_HUDDLE_STATE_KEY`, parent wrapper and removed peers deleted) that is 100% identical in data model and runtime behavior to a regular session.
