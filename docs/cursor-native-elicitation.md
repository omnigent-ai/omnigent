# Cursor-native Elicitation — Transcript-based Surfacing

**Status:** implemented
**Supersedes:** [`cursor-native-tui-mirror-plan.md`](./cursor-native-tui-mirror-plan.md) (pane-scrape design)
**Code:** `omnigent/cursor_native_permissions.py`, the `cursor-permission-request` hook in
`omnigent/server/routes/sessions.py`, runner wiring in
`omnigent/runner/native/orchestration.py`, `web/.../ApprovalCard.tsx`.

## Goal / behavior

Surface an Omnigent **elicitation card whenever the `cursor-agent` TUI gates a tool call or
asks a question**, answerable from the web **or** the embedded TUI. Cursor's own native gate
stays the source of truth — Omnigent never modifies cursor's JS bundle and never suppresses
the TUI prompt. The failure mode is benign: if detection ever breaks, the embedded TUI prompt
still works and the user answers there.

One exception: a session the *caller* launched with `--yolo` / `--force` / `-f` has already
declared it wants no approvals, and a card mirrored to a piloted parent is a stall nobody can
click. Those sessions answer lingering gates in the pane instead — see
[Yolo sessions](#yolo-sessions-run-everything) below.

Two interaction kinds are surfaced (both ride cursor's per-call "pending" mechanism):

1. **Tool-approval gates** — shell commands, file edit/create (`ApplyPatch`), `Delete`, MCP
   tools, etc. Rendered as an approve/reject card; answered with a keystroke.
2. **`AskQuestion`** — cursor's structured multiple-choice tool. Rendered as the existing
   `AskUserQuestion` form; answered by driving the TUI picker.

## Approach: detect in the transcript, deliver via the pane

```
cursor chat store.db (~/.cursor/chats/<md5(cwd)>/<chat-id>/store.db)
   │  pending tool call written as an assistant `tool-call` content part with
   │  providerOptions.cursor.pendingToolCallStartedAtMs and no matching tool-result
   ▼
[runner] supervise_cursor_transcript_elicitations  (tails the SAME store the forwarder mirrors)
   │  read_cursor_pending_tool_calls → settle-debounce → accept hint on screen?
   │  → POST /hooks/cursor-permission-request
   ▼
[server] publish response.elicitation_request → PARK   (_publish_and_wait_for_harness_elicitation)
   ▼
[web]    ApprovalCard / AskUserQuestionForm renders → user answers
   ▼
[server] return the verdict to the parked POST
   ▼
[runner] send tmux keystrokes into the pane:
            approval → `y` / `Escape`(+`Enter` to submit the rejection reason)
            question → picker navigation (Down × index, Space, Enter), or type into "Other"
```

If the pending call vanishes from the store while still parked (the user answered in the TUI,
or it executed), the runner POSTs `external_elicitation_resolved` to clear the card.

### Detection signal (the key fact)

Each `toolCallId` is classified by how its `tool-call` part appears in the store:

- **pending** — appears in an object **with** `providerOptions.cursor.pendingToolCallStartedAtMs`
  (cursor is blocking on it),
- **committed** — appears **without** the marker (cursor finalized it to run — auto-approved,
  or approved and now executing),
- **resolved** — has a `tool-result`.

> **active elicitation = pending AND NOT committed AND NOT resolved.**

The committed exclusion is the structural discriminator that removes the auto-approve flash
*without a timing guess*: empirically a call genuinely blocked on the human appears **only**
with the marker until answered (verified — a pending `Delete`: marker-only, zero no-marker
appearances), while an auto-approved/committed call appears without it. The pending call lives
**only inside cursor's binary protobuf checkpoint frames** — not as a plain-JSON `blobs` row —
so the reader (`read_cursor_pending_tool_calls`) byte-scans each blob for embedded JSON objects
rather than `json.loads`-ing the whole row.

**The marker alone is not proof of a gate on newer builds.** From cursor-agent 2026.12.01, the
marker stays on every in-flight call until it completes, including calls Cursor runs without
asking. A tool-approval card therefore also requires Cursor's parenthesised accept hint
(`→ Run (once) (y)`) in the visible pane. Outside yolo sessions (below), a pending call with no
hint on screen, or with a dead pane, gets no card; Cursor runs it, or the user answers in the
embedded terminal. Because the pane renders one gate at a time, at most one tool-approval card
is open at a time. The hint does not name its call, so when several calls without a card are
pending, the card goes only to the call whose command or path the pane shows; if no call or more
than one matches, no card appears.
`AskQuestion` keeps the marker-only path, because its picker has no `(y)` hint.

### Settle / debounce (small backstop)

With the committed-exclusion above doing the real work, the settle window is just a short
backstop (`_ELICITATION_SETTLE_S` = 0.5s) for the sub-poll race where cursor's marker frame is
observed a tick before its committed frame. It is intentionally short so a genuinely-gated
prompt that resolves quickly — e.g. a cursor **Auto-review retry** — still surfaces a card
rather than being suppressed. (An earlier 1.5s window suppressed exactly such a retry; the
discriminator is what let it shrink safely.)

### Keystroke delivery

The pane is still used to *deliver* the verdict. An approval verdict is sent only while its gate
is still on screen (the accept hint, or for a decline the rejection-reason sub-prompt below): if
the gate closed while the card was open, no `y` or `Escape` is typed into Cursor's composer. A capture without the hint is retried briefly before giving
up, so a frame caught mid-redraw does not drop the verdict. Two gotchas, both handled in
`_send_cursor_keys`:

- **Send keys one at a time** with a short gap and a longer settle before `Enter` — the cursor
  TUI re-renders between keys and **drops a back-to-back burst** sent in one `tmux send-keys`
  call. (Single-key approvals were unaffected, which is why this only surfaced with the
  multi-key `AskQuestion` picker.)
- **Reject is a two-step.** Cursor's tool-reject doesn't dismiss on the decline key alone — it
  opens a *"Reason for rejection (Enter to submit, Esc to cancel)"* sub-prompt. The approval
  decline path submits an empty reason with `Enter`, so the TUI doesn't park at the reason
  input. `Enter` is sent only once a capture shows that sub-prompt, so it never confirms the
  gate's default `Run (once)`. The server interrupts the session (`Escape`) before it returns a
  decline, so the runner first waits briefly for the sub-prompt; it sends the decline key itself
  only if the gate is still showing (always for a cancel, which has no interrupt).
  (The `AskQuestion` picker's "Esc to skip" dismisses cleanly, so the question decline is a
  single key.)

### Yolo sessions (Run Everything)

A session launched with `--yolo` / `--force` / `-f` (`cursor_launch_args_enable_yolo`) still
occasionally leaves a pending marker behind. Mirroring that as a card stalls a piloted parent
that has no human to click it, so the supervisor answers it in the pane instead — with the
opposite default of the rest of this design, so the accept is deliberately fail-closed:

- **Only while cursor is asking.** `capture_cursor_pane` must show cursor's parenthesised
  accept hint (`→ Run (once) (y)`). A stale marker with no gate rendered gets no keystroke —
  `tmux send-keys y` would type a literal `y` into the composer, which then prepends itself to
  whatever the user types next in the embedded terminal.
- **Waits for a visible gate.** An absent accept hint neither spends the retry budget nor
  surfaces a card. Checkpoint markers can outlive an approval or precede its rendering; a
  delayed transcript update must not create an approval for a call Cursor already accepted.
  If Cursor changes its key hints, the native prompt remains available in the embedded terminal.
- **Bounded retries with backoff.** A visible gate gets 30 seconds from its first accept attempt,
  with delays of 2, 4, then 5 seconds between retries. The delay applies across pending markers
  in the same pane, so several calls cannot send a burst of keys. When the prompt
  disappears, its retry state resets. Empty or failed captures preserve the deadline. The last
  accept gets its full retry delay before fallback, so the 30-second limit is approximate.
- **Falls back to the card.** A dead pane, a send tmux rejects, or a gate still **visible** after
  the retry budget surfaces the ordinary ApprovalCard. No further auto-accept runs while a
  surfaced prompt is awaiting an answer.
- **`AskQuestion` is excluded** — a question is human input, not a gate `y` can answer.
- Because a gate answered this way is never seen by a human, the accept logs the tool name and
  an argument preview at INFO: that line is the only record Omnigent approved the call.

The attempt counters are in-memory, so a runner restart re-tries a call that is still pending.

### Interrupts and the parent's result

An Escape sent to Cursor requests an interruption; it does not prove the turn stopped. The
runner waits for Cursor's [`stop` hook](https://cursor.com/docs/agent/hooks#stop) to report
`completed`, `aborted`, or `error`, and the forwarder carries that outcome to the parent's inbox.
A child that finishes despite Escape keeps its result. An aborted child is reported as
cancelled, retaining any partial output. Explicitly stopping the session still kills the
terminal and reports cancellation immediately.

### AskQuestion specifics

- Rendered via the existing web form: the runner stamps the full questions as the **structured
  `ask_user_question` hook field** (uncapped), with an `AskUserQuestion(...)` `content_preview`
  as the ≤1024-char legacy fallback. cursor's `prompt`/`label` are mapped to the web's
  `question`/`label`; each question `id` is preserved.
- Answered by translating the chosen option labels (keyed by question `id`) into picker
  keystrokes; a value matching no option targets the trailing "Other (type to answer)" row.

## Why this replaced the pane-scrape plan

The original plan (`cursor-native-tui-mirror-plan.md`) chose to **scrape the rendered TUI pane**
and answer with keystrokes. Its central justification:

> "The transcript JSONL and the chat `store.db` contain only the user message while an approval
> is pending (the decision lives in memory), so a clean file-tail channel is not available —
> scraping the pane is required."

**That premise was incorrect — and it was an investigation gap, not a cursor-version change.**
Empirically, cursor chat stores from **June 18–19** (the same `2026.06.19` era the plan was
written against) already contain `pendingToolCallStartedAtMs` — the exact signal this design
keys on. The pending decision *is* persisted; it just lives inside the **binary protobuf
checkpoint frames**, which don't decode as a plain-JSON blob. An inspection that reads the
store the way the forwarder does (`_blob_to_item` → `json.loads`, skipping binary blobs as
"Merkle-tree node, not a message") sees only the user message and concludes the decision is
in-memory. Byte-scanning the frames for embedded JSON reveals the pending tool call.

### What the transcript channel wins over pane-scraping

- **No prompt-wording allowlist.** Pane-scraping recognized prompts by verb regex
  (`run|allow|approve|…`), so it silently missed prompts whose accept verb fell outside it —
  e.g. the file-deletion gate *"Delete this file? → Delete (y) / Keep (n)"* (the bug that
  motivated this rewrite). The transcript path captures **every** gated tool kind uniformly.
- **Solves the plan's "tricky part" (dedup).** The plan flagged identity for identical
  consecutive commands as the hard problem and pointed at a "hook-assisted hybrid" to borrow a
  stable `tool_use_id`. The transcript gives us cursor's stable `toolCallId` directly — used as
  the dedup key and to mint the elicitation id — so that edge case disappears.
- **Structured data** (`toolName` + `args`) instead of regex-parsed pane text.

### What we kept from the plan

- Cursor's native gate remains authoritative; no bundle modification; benign failure mode.
- The pane is still the delivery channel for the verdict keystroke.
- The server hook, parking machinery (`_publish_and_wait_for_harness_elicitation`),
  `external_elicitation_resolved`, and the web `ApprovalCard` are reused unchanged (the
  `AskQuestion` form reuses Claude's `AskUserQuestion` renderer).

## Known gaps / follow-ups

- **Duplicate cursor sessions in one cwd.** The forwarder arbitrates a single owner
  (`_chat_claimed_by_other`); the elicitation detector does not, so two same-cwd sessions could
  double-surface. Low likelihood; not yet addressed.
- **Store schema is private and version-sensitive.** Confirmed against cursor-agent 2026.06.24
  (and the marker present back to 2026.06.18). 2026.12.01 keeps the marker on in-flight calls,
  which is why cards now also require the on-screen accept hint. Failure stays benign (TUI gate
  authoritative).
- **The accept hint does not name its call.** With several calls pending (parallel tool calls),
  a card needs the call's command or path in the pane; a gate whose text differs from the call's
  arguments then gets no card and is answered in the embedded terminal. On 2026.12.01 a card
  answered in the TUI can stay open until its tool finishes, because its marker remains, and
  holds back the next card until then. A verdict sent to it is dropped unless another gate is on
  screen.
- **Why a `--yolo` session gates at all is unconfirmed.** cursor documents `--force` as "force
  allow commands unless explicitly denied", so a surviving gate may be one cursor deliberately
  held back (a user deny rule, or a server-side classifier). The auto-accept above answers it
  anyway, which is what the flag asks for; the pane check is what keeps that from becoming a
  blind keystroke.
- **Keystroke delivery assumes** the picker's key bindings
  (`Down`/`Space`/`Enter`, highlight resets per question). Verified live; re-check on cursor
  upgrades.
- **Workspace-trust modal** (first-run) is not a tool call, so it isn't surfaced — answerable
  only in the TUI.
