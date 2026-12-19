import { act, renderHook } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { Bubble, RenderItem } from "@/lib/renderItems";
import type { RoutingScope } from "@/lib/routingDecision";
import type { ToolExecution } from "@/lib/blocks";
import { FALLBACK_SERVER_INFO, type ServerInfo } from "@/lib/capabilities";
import type { Session } from "@/lib/types";
import {
  BUILTIN_SLASH_COMMANDS,
  isSlashCommandText,
  slashCommandMatches,
} from "@/components/SlashCommandMenu";
import { isSessionSharedWithOthers } from "@/lib/permissionsApi";
import {
  consumePendingInitialPrompt,
  setPendingInitialPrompt,
  type PendingInitialPrompt,
} from "@/store/chatStore";
import {
  buildPendingBubbles,
  buildSlashCommandMap,
  composerOffersClear,
  vendorCommandsForSession,
  composerOffersLoop,
  composerOffersRewind,
  buildSlashCommandWithArgsSet,
  collectBubbleMarkdown,
  collectPendingElicitations,
  computeIsWorking,
  computeShowsWorking,
  hasSentNativeInputPending,
  useWorkingSignals,
  containsMarkdownTable,
  dispatchInitialPrompt,
  initialPromptAgentId,
  useInitialPromptDispatch,
  failedSessionLastError,
  isComposerReadOnly,
  isCostRoutingEligible,
  isSubagentRoutingEligible,
  isUnboundCodingFork,
  mergePendingBubbles,
  opensResumePicker,
  reorderCommittedRequestElicitations,
  shouldSendInitialPrompt,
  shouldShowAuthorBadge,
  shouldShowWorkingIndicator,
  MAX_WARM_TERMINAL_SURFACES,
  shouldMountTerminalSurface,
  shouldShowTerminalSurface,
  updateWarmTerminalSurfaces,
  type WarmTerminalEntry,
  isBackgroundTasksOnly,
  stripGatedSubagentRoutingChips,
  stripPendingElicitations,
  unboundSessionResumableInApp,
  WORKING_MESSAGES,
  workingIndicatorLabel,
} from "./ChatPage";
import { TERMINAL_PROMPT_BLOCKED_ON } from "@/lib/events";
import { modelPickerKindForConv } from "@/lib/composerCapabilities";
import { nativeCodingAgentForHarness, WRAPPER_LABEL_KEY } from "@/lib/nativeCodingAgents";
import { readOnlyReasonForSessionLabels } from "@/lib/sessionCapabilities";
import { subAgentComposerLabel } from "@/shell/subagentLabel";

// The Composer's read-only and disabled states are derived from
// permissionLevel. These tests pin the derivation logic so a
// refactor can't accidentally let read-only users send messages
// or hide the share button from managers.

function composerState(permissionLevel: number | null) {
  const isReadOnly = isComposerReadOnly(permissionLevel, null, null);
  const canType = !isReadOnly;
  const canSubmit = !isReadOnly;
  return { isReadOnly, canType, canSubmit };
}

describe("Composer permission gating", () => {
  it("read-only (level 1) disables textarea and submit", () => {
    const state = composerState(1);
    expect(state.isReadOnly).toBe(true);
    expect(state.canType).toBe(false);
    expect(state.canSubmit).toBe(false);
  });

  it("edit (level 2) allows typing and submitting", () => {
    const state = composerState(2);
    expect(state.isReadOnly).toBe(false);
    expect(state.canType).toBe(true);
    expect(state.canSubmit).toBe(true);
  });

  it("manage (level 3) allows typing and submitting", () => {
    const state = composerState(3);
    expect(state.isReadOnly).toBe(false);
    expect(state.canType).toBe(true);
  });

  it("owner (level 4) allows typing and submitting", () => {
    const state = composerState(4);
    expect(state.isReadOnly).toBe(false);
    expect(state.canType).toBe(true);
  });

  it("null permission (no auth) allows typing and submitting", () => {
    const state = composerState(null);
    expect(state.isReadOnly).toBe(false);
    expect(state.canType).toBe(true);
  });

  it("a structural read-only reason locks the composer at any level", () => {
    expect(isComposerReadOnly(4, "Mirrored transcript", null)).toBe(true);
    expect(isComposerReadOnly(null, "Mirrored transcript", null)).toBe(true);
  });

  it("a temporary send block keeps the level-1 startup fallback editable", () => {
    // A client-only conversation falls back to level 1 before its session
    // exists; the send block, not read-only, is what holds submission.
    expect(isComposerReadOnly(1, null, "Starting the session…")).toBe(false);
  });
});

describe("Composer structural read-only reasons", () => {
  it("uses the closed-session reason when the live snapshot is closed", () => {
    expect(
      readOnlyReasonForSessionLabels(
        { labels: { "omnigent.closed": "true" } },
        { labels: { "omnigent.wrapper": "claude-code-native-ui-subagent" } },
      ),
    ).toBe("This sub-agent session is closed");
  });

  it("falls back to the sidebar wrapper label for native read-only children", () => {
    expect(
      readOnlyReasonForSessionLabels(null, {
        labels: { "omnigent.wrapper": "claude-code-native-ui-subagent" },
      }),
    ).toBe("Claude Code sub-agents are read-only");
  });

  it.each(
    [undefined, "false", "true"].flatMap((support) =>
      [true, false].map((live) => ({ support, live })),
    ),
  )("gates closed codex /side recovery (live: $live, support: $support)", ({ live, support }) => {
    const session = {
      labels: {
        "omnigent.closed": "true",
        "omnigent.wrapper": "codex-native-ui-subagent",
        "omnigent.codex_native.agent_nickname": "Side chat",
        ...(support === undefined ? {} : { "omnigent.codex_native.side_chat_resume": support }),
      },
    };
    expect(readOnlyReasonForSessionLabels(live ? session : null, live ? null : session)).toBe(
      support === "true" ? null : "This sub-agent session is closed",
    );
  });

  it("keeps the generic closed reason for a non-side-chat codex sub-agent", () => {
    expect(
      readOnlyReasonForSessionLabels(
        {
          labels: {
            "omnigent.closed": "true",
            "omnigent.wrapper": "codex-native-ui-subagent",
            "omnigent.codex_native.agent_nickname": "reviewer",
          },
        },
        null,
      ),
    ).toBe("This sub-agent session is closed");
  });

  it("returns null for editable sessions without structural labels", () => {
    expect(readOnlyReasonForSessionLabels({ labels: {} }, { labels: {} })).toBeNull();
  });
});

describe("Terminal-first surface selection", () => {
  it("keeps Terminal view selected even when the runner is offline", () => {
    expect(
      shouldShowTerminalSurface("conv_stopped", { isTerminalFirst: true, view: "terminal" }, false),
    ).toBe(true);
  });

  it("does not show Terminal view for chat mode or non-terminal-first sessions", () => {
    expect(
      shouldShowTerminalSurface("conv_terminal", { isTerminalFirst: true, view: "chat" }, true),
    ).toBe(false);
    expect(
      shouldShowTerminalSurface("conv_regular", { isTerminalFirst: false, view: "terminal" }, true),
    ).toBe(false);
  });

  it("pre-warms the surface in chat view once a terminal is reachable", () => {
    // Mounted (hidden) so the attach dials in the background and the
    // first flip to Terminal is instant.
    expect(
      shouldMountTerminalSurface("conv_terminal", {
        isTerminalFirst: true,
        view: "chat",
        terminalsAvailable: true,
      }),
    ).toBe(true);
  });

  it("keeps the surface mounted while the view is open even with no terminal", () => {
    // The surface owns the "No terminals available" / reconnect states.
    expect(
      shouldMountTerminalSurface("conv_stopped", {
        isTerminalFirst: true,
        view: "terminal",
        terminalsAvailable: false,
      }),
    ).toBe(true);
  });

  it("does not pre-warm with no reachable terminal or for non-terminal-first sessions", () => {
    // A hidden mount here would just dial a dead runner…
    expect(
      shouldMountTerminalSurface("conv_stopped", {
        isTerminalFirst: true,
        view: "chat",
        terminalsAvailable: false,
      }),
    ).toBe(false);
    // …and non-terminal-first sessions have no main terminal surface at all.
    expect(
      shouldMountTerminalSurface("conv_regular", {
        isTerminalFirst: false,
        view: "chat",
        terminalsAvailable: true,
      }),
    ).toBe(false);
    expect(shouldMountTerminalSurface(null, null)).toBe(false);
  });
});

describe("failedSessionLastError", () => {
  const error = { code: "runner_failed_to_start", message: "host authentication failed" };

  it("surfaces the error for a failed session", () => {
    expect(failedSessionLastError({ status: "failed", lastTaskError: error })).toEqual(error);
  });

  it("hides a stale error on a session that is no longer failed", () => {
    expect(failedSessionLastError({ status: "running", lastTaskError: error })).toBeNull();
  });

  it("returns null for a failed session with no error, or no session", () => {
    expect(failedSessionLastError({ status: "failed" })).toBeNull();
    expect(failedSessionLastError(null)).toBeNull();
  });
});

describe("Warm terminal-surface LRU", () => {
  it("moves a revisited session to the most-recent end without duplicating it", () => {
    const warmed = updateWarmTerminalSurfaces(
      [
        { conversationId: "conv_a", readOnly: false },
        { conversationId: "conv_b", readOnly: false },
      ],
      "conv_a",
      false,
    );
    expect(warmed.map((e) => e.conversationId)).toEqual(["conv_b", "conv_a"]);
  });

  it("evicts the least-recent session past the cap", () => {
    const ids = Array.from({ length: MAX_WARM_TERMINAL_SURFACES + 1 }, (_, i) => `conv_${i}`);
    let warmed: WarmTerminalEntry[] = [];
    for (const id of ids) {
      warmed = updateWarmTerminalSurfaces(warmed, id, false);
    }
    // The oldest fell out: its hidden surface unmounts and its attach is
    // disposed, keeping the cache from accumulating a tmux attach for
    // every session ever visited.
    expect(warmed.map((e) => e.conversationId)).toEqual(ids.slice(1));
    expect(warmed).toHaveLength(MAX_WARM_TERMINAL_SURFACES);
  });

  it("refreshes the readOnly snapshot for the re-inserted session only", () => {
    // Permission hydrates late for the active session; a warm background
    // session must keep the snapshot from when IT was active.
    const warmed = updateWarmTerminalSurfaces(
      [
        { conversationId: "conv_a", readOnly: true },
        { conversationId: "conv_b", readOnly: false },
      ],
      "conv_b",
      true,
    );
    expect(warmed).toEqual([
      { conversationId: "conv_a", readOnly: true },
      { conversationId: "conv_b", readOnly: true },
    ]);
  });
});

// Share button visibility logic (mirrored from AppShell)
function shareButtonState(permissionLevel: number | null) {
  const canManage = permissionLevel === null || permissionLevel >= 3;
  return { canManage };
}

describe("Share button permission gating", () => {
  it("enabled for manage (level 3)", () => {
    expect(shareButtonState(3).canManage).toBe(true);
  });

  it("enabled for owner (level 4)", () => {
    expect(shareButtonState(4).canManage).toBe(true);
  });

  it("disabled for edit (level 2)", () => {
    expect(shareButtonState(2).canManage).toBe(false);
  });

  it("disabled for read (level 1)", () => {
    expect(shareButtonState(1).canManage).toBe(false);
  });

  it("enabled when null (no auth)", () => {
    expect(shareButtonState(null).canManage).toBe(true);
  });
});

interface ActiveTurnComposerStateInput {
  isWorking: boolean;
  value?: string;
  fileCount?: number;
  disabled?: boolean;
  permissionLevel?: number | null;
}

// Mirrors the Composer button state: an active turn with no draft becomes
// an interrupt button, but typed text or attachments keep the submit path
// available so follow-ups can be queued.
function activeTurnComposerState({
  isWorking,
  value = "",
  fileCount = 0,
  disabled = false,
  permissionLevel = null,
}: ActiveTurnComposerStateInput) {
  const isReadOnly = permissionLevel === 1;
  const hasDraft = value.trim().length > 0 || fileCount > 0;
  const showInterruptButton = isWorking && !hasDraft;
  const submitDisabled = showInterruptButton ? isReadOnly : !hasDraft || disabled || isReadOnly;
  return {
    hasDraft,
    showInterruptButton,
    submitDisabled,
    ariaLabel: showInterruptButton ? "Interrupt" : "Send",
  };
}

describe("Composer active-turn controls", () => {
  it("shows an enabled interrupt button while working with an empty draft", () => {
    expect(activeTurnComposerState({ isWorking: true })).toEqual({
      hasDraft: false,
      showInterruptButton: true,
      submitDisabled: false,
      ariaLabel: "Interrupt",
    });
  });

  it("keeps send mode available for queued follow-ups while working", () => {
    expect(activeTurnComposerState({ isWorking: true, value: "follow up" })).toMatchObject({
      hasDraft: true,
      showInterruptButton: false,
      submitDisabled: false,
      ariaLabel: "Send",
    });
  });

  it("keeps send mode available for file-only follow-ups while working", () => {
    expect(activeTurnComposerState({ isWorking: true, fileCount: 1 })).toMatchObject({
      hasDraft: true,
      showInterruptButton: false,
      submitDisabled: false,
      ariaLabel: "Send",
    });
  });

  it("does not let read-only users interrupt or send", () => {
    expect(activeTurnComposerState({ isWorking: true, permissionLevel: 1 })).toMatchObject({
      showInterruptButton: true,
      submitDisabled: true,
    });
    expect(
      activeTurnComposerState({ isWorking: true, value: "follow up", permissionLevel: 1 }),
    ).toMatchObject({
      showInterruptButton: false,
      submitDisabled: true,
    });
  });
});

// ── shouldShowAuthorBadge ──────────────────────────────────────────────────

describe("shouldShowAuthorBadge", () => {
  it("badges another contributor's message in a shared session", () => {
    expect(shouldShowAuthorBadge("bob@example.com", "alice@example.com", true)).toBe(true);
  });

  it("never badges the viewer's own message", () => {
    // The UX guidance: you know what you sent — avatars mark OTHER
    // contributors only. A true here would put your own circle on
    // every message you write in a shared session.
    expect(shouldShowAuthorBadge("alice@example.com", "alice@example.com", true)).toBe(false);
  });

  it("hides the badge when no author is attached", () => {
    // Agent/tool/system output and pre-attribution history both leave
    // createdBy undefined; neither should carry a human author badge.
    expect(shouldShowAuthorBadge(undefined, "alice@example.com", true)).toBe(false);
  });

  it("hides the badge in an unshared session", () => {
    // Solo sessions have no co-viewers to attribute messages to, even
    // when createdBy is stamped.
    expect(shouldShowAuthorBadge("bob@example.com", "alice@example.com", false)).toBe(false);
  });

  it("badges foreign authors even when the viewer has no identity", () => {
    // A null viewer (identity not yet resolved) still sees other
    // contributors' badges in a shared session — author !== null.
    expect(shouldShowAuthorBadge("bob@example.com", null, true)).toBe(true);
  });
});

// ── isSessionSharedWithOthers ───────────────────────────────────────────────

describe("isSessionSharedWithOthers", () => {
  it("is shared when another principal owns the session (shared with the viewer)", () => {
    expect(isSessionSharedWithOthers("alice@example.com", "bob@example.com", undefined)).toBe(true);
  });

  it("is private for a solo session the viewer owns with only their own grant", () => {
    expect(
      isSessionSharedWithOthers("alice@example.com", "alice@example.com", [
        { user_id: "alice@example.com" },
      ]),
    ).toBe(false);
  });

  it("is shared once the owner grants another user", () => {
    expect(
      isSessionSharedWithOthers("alice@example.com", "alice@example.com", [
        { user_id: "alice@example.com" },
        { user_id: "bob@example.com" },
      ]),
    ).toBe(true);
  });

  it("treats a public grant as shared", () => {
    expect(
      isSessionSharedWithOthers("alice@example.com", "alice@example.com", [
        { user_id: "__public__" },
      ]),
    ).toBe(true);
  });

  it("is private while the owner's grant list is still loading", () => {
    // undefined grants (query disabled / in-flight) must not flash labels on.
    expect(isSessionSharedWithOthers("alice@example.com", "alice@example.com", undefined)).toBe(
      false,
    );
  });

  it("is private in single-user mode (no owner, no viewer)", () => {
    expect(isSessionSharedWithOthers(null, null, undefined)).toBe(false);
  });
});

// ── buildPendingBubbles ────────────────────────────────────────────────────

describe("buildPendingBubbles", () => {
  const pending = [{ tempId: "tmp_1", content: [{ type: "input_text" as const, text: "hello" }] }];

  it("stamps the viewer's own author so the optimistic bubble is labeled live", () => {
    // The own-message parity fix: a pending send shows the viewer's name
    // immediately, instead of staying blank until session.input.consumed
    // promotes it.
    const [bubble] = buildPendingBubbles(pending, "alice@example.com") as [
      Extract<Bubble, { kind: "user" }>,
    ];
    expect(bubble.kind).toBe("user");
    expect(bubble.itemId).toBe("tmp_1");
    expect(bubble.content).toEqual([{ type: "input_text", text: "hello" }]);
    expect(bubble.createdBy).toBe("alice@example.com");
  });

  it("leaves the bubble unlabeled when self-author is null (local / unresolved)", () => {
    // getCurrentAuthorId() returns null in single-user mode and before
    // identity resolves; the optimistic bubble must not carry an author.
    const [bubble] = buildPendingBubbles(pending, null) as [Extract<Bubble, { kind: "user" }>];
    expect(bubble.createdBy).toBeUndefined();
  });

  it("prefers p.author over the viewer selfAuthor for snapshot-replayed entries", () => {
    // A collaborator reconnecting to a shared session re-hydrates pending
    // entries from the server snapshot. Those entries carry the original
    // sender's email in p.author. buildPendingBubbles must use that
    // value instead of the reconnecting viewer's identity — otherwise the
    // bubble would show Alice's email on a message that Bob sent.
    const replayedPending = [
      {
        tempId: "tmp_snap",
        content: [{ type: "input_text" as const, text: "hi" }],
        author: "bob@example.com",
      },
    ];
    const [bubble] = buildPendingBubbles(replayedPending, "alice@example.com") as [
      Extract<Bubble, { kind: "user" }>,
    ];
    // p.author ("bob") wins over the viewer's selfAuthor ("alice").
    expect(bubble.createdBy).toBe("bob@example.com");
  });

  it("carries the send-time stamp; replayed entries show no re-stamped time", () => {
    // A fresh send was stamped once in the store at send time — the
    // optimistic bubble shows THAT time, not a drifting render-time
    // Date.now(). Snapshot-replayed entries carry no stamp (the server
    // has none for pending inputs), so the bubble renders no timestamp
    // rather than pretending the reload time was the send time.
    const [stamped] = buildPendingBubbles(
      [
        {
          tempId: "tmp_2",
          content: [{ type: "input_text" as const, text: "hi" }],
          createdAtS: 1_753_900_000,
        },
      ],
      null,
    ) as [Extract<Bubble, { kind: "user" }>];
    expect(stamped.createdAtS).toBe(1_753_900_000);
    const [replayed] = buildPendingBubbles(
      [{ tempId: "tmp_3", content: [{ type: "input_text" as const, text: "hi" }] }],
      null,
    ) as [Extract<Bubble, { kind: "user" }>];
    expect(replayed.createdAtS).toBeUndefined();
  });

  it("flags only mid-turn sends as awaiting the agent", () => {
    const [midTurn, plain] = buildPendingBubbles(
      [{ ...pending[0]!, sentMidTurn: true }, pending[0]!],
      null,
    ) as [Extract<Bubble, { kind: "user" }>, Extract<Bubble, { kind: "user" }>];
    expect(midTurn.awaitingAgent).toBe(true);
    expect(plain.awaitingAgent).toBeUndefined();
  });
});

// ── mergePendingBubbles ────────────────────────────────────────────────────

// Shared bubble builders for the request-elicitation ordering tests.
const userBubble = (id: string): Bubble => ({
  kind: "user",
  itemId: id,
  content: [{ type: "input_text", text: id }],
});
const assistantText = (id: string): Bubble => ({
  kind: "assistant",
  responseId: id,
  stableId: id,
  lifecycle: "completed",
  error: null,
  items: [{ kind: "text", itemId: id, text: "hi", final: true }],
});
// A card with no turn to anchor to carries the `elicit_*` response id
// blockStream stamps for exactly that case; pass `responseId` to model a
// card that DOES belong to a turn (an inline approval, or a question card
// the walker split into its own bubble).
const elicitationBubble = (id: string, phase: string, responseId = `elicit_${id}`): Bubble => ({
  kind: "assistant",
  responseId,
  stableId: id,
  lifecycle: "completed",
  error: null,
  items: [
    {
      kind: "elicitation",
      itemId: id,
      elicitationId: id,
      message: "Continue?",
      phase,
      policyName: "session_cost_budget",
      contentPreview: "{}",
      requestedSchema: {},
      status: "pending",
      response: null,
    },
  ],
});
const routingChipBubble = (id: string, scope: RoutingScope): Bubble => ({
  kind: "routing_decision",
  itemId: id,
  model: "databricks-claude-sonnet-5",
  applied: true,
  rationale: "trivial task -> cheapest arm",
  routing: { scope },
});
const bubbleIds = (bubbles: Bubble[]): string[] =>
  bubbles.map((b) => (b.kind === "assistant" ? b.stableId : b.itemId));

describe("mergePendingBubbles", () => {
  it("appends pending bubbles at the end when nothing trails", () => {
    const committed = [userBubble("u1"), assistantText("a1")];
    const pending = [userBubble("pend_1")];
    const merged = mergePendingBubbles(committed, pending);
    expect(merged.map((b) => (b.kind === "assistant" ? b.stableId : b.itemId))).toEqual([
      "u1",
      "a1",
      "pend_1",
    ]);
  });

  it("returns committed unchanged when there are no pending bubbles", () => {
    const committed = [userBubble("u1"), elicitationBubble("e1", "request")];
    const merged = mergePendingBubbles(committed, []);
    expect(merged).toBe(committed);
  });

  it("splices the pending prompt ABOVE a trailing request-phase elicitation card", () => {
    // The bug: a REQUEST-phase ASK parks the user message server-side, so
    // it stays an optimistic pending bubble while its card arrives as a
    // committed bubble — appending after the card would show the approval
    // prompt above the message that triggered it.
    const committed = [assistantText("a1"), elicitationBubble("e1", "request")];
    const pending = [userBubble("pend_1")];
    const merged = mergePendingBubbles(committed, pending);
    expect(merged.map((b) => (b.kind === "assistant" ? b.stableId : b.itemId))).toEqual([
      "a1",
      "pend_1",
      "e1",
    ]);
  });

  it("splices above a run of multiple trailing request-phase elicitations", () => {
    const committed = [elicitationBubble("e1", "request"), elicitationBubble("e2", "request")];
    const pending = [userBubble("pend_1")];
    const merged = mergePendingBubbles(committed, pending);
    expect(merged.map((b) => (b.kind === "assistant" ? b.stableId : b.itemId))).toEqual([
      "pend_1",
      "e1",
      "e2",
    ]);
  });

  it("splices the pending prompt ABOVE a create-time routing chip", () => {
    // A pinned Smart Routing create routes before the pane launches, so the
    // session-scope chip is the whole committed timeline while the landing
    // composer's prompt is still optimistic. Appending after it would show
    // the chip above the message — and move it below a beat later, when the
    // server persists the message and the walker pairs them.
    const committed = [routingChipBubble("rd_create", "session")];
    const merged = mergePendingBubbles(committed, [userBubble("pend_1")]);
    expect(bubbleIds(merged)).toEqual(["pend_1", "rd_create"]);
  });

  it("splices above a create whose session AND turn chip both landed first", () => {
    const committed = [
      routingChipBubble("rd_create", "session"),
      routingChipBubble("rd_turn", "turn"),
    ];
    const merged = mergePendingBubbles(committed, [userBubble("pend_1")]);
    expect(bubbleIds(merged)).toEqual(["pend_1", "rd_create", "rd_turn"]);
  });

  it("does NOT lift a new prompt above a chip already paired with its message", () => {
    const committed = [userBubble("u1"), routingChipBubble("rd_1", "turn")];
    const merged = mergePendingBubbles(committed, [userBubble("pend_1")]);
    expect(bubbleIds(merged)).toEqual(["u1", "rd_1", "pend_1"]);
  });

  it("does NOT lift a new prompt above a trailing sub-agent chip", () => {
    // Sub-agent chips render standalone where the spawn happened — they are
    // not a verdict on the message being typed.
    const committed = [routingChipBubble("rd_spawn", "native_subagent")];
    const merged = mergePendingBubbles(committed, [userBubble("pend_1")]);
    expect(bubbleIds(merged)).toEqual(["rd_spawn", "pend_1"]);
  });

  it("does NOT reorder for a tool_call-phase elicitation (message already committed)", () => {
    // A tool_call ASK fires after the user message is committed into the
    // timeline, so the trailing append is correct — only request-phase
    // cards need the prompt lifted above them.
    const committed = [userBubble("u1"), elicitationBubble("e1", "tool_call")];
    const pending = [userBubble("pend_1")];
    const merged = mergePendingBubbles(committed, pending);
    expect(merged.map((b) => (b.kind === "assistant" ? b.stableId : b.itemId))).toEqual([
      "u1",
      "e1",
      "pend_1",
    ]);
  });
});

// ── reorderCommittedRequestElicitations ─────────────────────────────────────

describe("reorderCommittedRequestElicitations", () => {
  it("swaps an approved request card below the user message it gated", () => {
    // After approval the parked message is consumed into `blocks` AFTER
    // the card, giving [card, message]. The card must drop below the
    // prompt that triggered it.
    const committed = [elicitationBubble("e1", "request"), userBubble("u1")];
    expect(bubbleIds(reorderCommittedRequestElicitations(committed))).toEqual(["u1", "e1"]);
  });

  it("swaps a cursor-native pre_tool_use card below the user message it gated", () => {
    // cursor-native's standalone approval card arrives in the live stream
    // before the forwarder mirrors the triggering user message, giving
    // [card, message]. It must drop below the prompt, exactly like REQUEST.
    const committed = [elicitationBubble("e1", "pre_tool_use"), userBubble("u1")];
    expect(bubbleIds(reorderCommittedRequestElicitations(committed))).toEqual(["u1", "e1"]);
  });

  it("keeps the card between the prompt and the assistant response", () => {
    const committed = [
      assistantText("a0"),
      elicitationBubble("e1", "request"),
      userBubble("u1"),
      assistantText("a1"),
    ];
    expect(bubbleIds(reorderCommittedRequestElicitations(committed))).toEqual([
      "a0",
      "u1",
      "e1",
      "a1",
    ]);
  });

  it("leaves a lone request card (declined / still pending) untouched and returns same ref", () => {
    const committed = [assistantText("a0"), elicitationBubble("e1", "request")];
    const result = reorderCommittedRequestElicitations(committed);
    expect(result).toBe(committed);
  });

  it("does NOT reorder a tool_call-phase card followed by a user message", () => {
    const committed = [elicitationBubble("e1", "tool_call"), userBubble("u1")];
    const result = reorderCommittedRequestElicitations(committed);
    expect(result).toBe(committed);
    expect(bubbleIds(result)).toEqual(["e1", "u1"]);
  });

  it("does NOT reorder a card anchored to a turn", () => {
    // A question/plan card the walker split out of its turn keeps that
    // turn's response id. It gated nothing — the message after it is a NEW
    // prompt — so lifting the prompt above it would reorder history.
    const committed = [elicitationBubble("e1", "pre_tool_use", "resp_1"), userBubble("u1")];
    const result = reorderCommittedRequestElicitations(committed);
    expect(result).toBe(committed);
    expect(bubbleIds(result)).toEqual(["e1", "u1"]);
  });
});

// ── pinned elicitations ─────────────────────────────────────────────────────

// Assistant bubble carrying arbitrary render items — lets these tests mix a
// card with trailing text (the "card + a bunch of text" case that motivated
// pinning) and toggle a card's answered status.
const assistantWith = (id: string, items: RenderItem[]): Bubble => ({
  kind: "assistant",
  responseId: id,
  stableId: id,
  lifecycle: "completed",
  error: null,
  items,
});
const textItem = (id: string): RenderItem => ({
  kind: "text",
  itemId: id,
  text: "hi",
  final: true,
});
const elicitItem = (id: string, status: "pending" | "responded"): RenderItem => ({
  kind: "elicitation",
  itemId: id,
  elicitationId: id,
  message: "Continue?",
  phase: "tool_call",
  policyName: "p",
  contentPreview: "{}",
  requestedSchema: {},
  status,
  response: status === "responded" ? { action: "accept" } : null,
});
const pendingIds = (items: RenderItem[]): string[] =>
  items.map((item) => (item.kind === "elicitation" ? item.elicitationId : ""));

describe("collectPendingElicitations", () => {
  it("collects pending cards across bubbles in document order (newest last)", () => {
    const bubbles = [
      assistantWith("a1", [elicitItem("e1", "pending")]),
      userBubble("u1"),
      assistantWith("a2", [textItem("t1"), elicitItem("e2", "pending")]),
    ];
    expect(pendingIds(collectPendingElicitations(bubbles))).toEqual(["e1", "e2"]);
  });

  it("ignores answered cards and user bubbles", () => {
    const bubbles = [
      userBubble("u1"),
      assistantWith("a1", [elicitItem("e1", "responded")]),
      assistantWith("a2", [elicitItem("e2", "pending")]),
    ];
    expect(pendingIds(collectPendingElicitations(bubbles))).toEqual(["e2"]);
  });

  it("returns an empty list when nothing is pending", () => {
    const bubbles = [userBubble("u1"), assistantText("a1")];
    expect(collectPendingElicitations(bubbles)).toEqual([]);
  });
});

describe("stripPendingElicitations", () => {
  it("removes a pending card but keeps the trailing text in the same bubble", () => {
    // The motivating case: the agent emits a card AND a bunch of text. The
    // card floats to the bottom (removed here); the text stays inline.
    const bubbles = [assistantWith("a1", [elicitItem("e1", "pending"), textItem("t1")])];
    const stripped = stripPendingElicitations(bubbles);
    const a1 = stripped[0] as Extract<Bubble, { kind: "assistant" }>;
    expect(a1.items.map((item) => item.kind)).toEqual(["text"]);
  });

  it("leaves answered cards inline", () => {
    const bubbles = [assistantWith("a1", [elicitItem("e1", "responded")])];
    const stripped = stripPendingElicitations(bubbles);
    expect(stripped).toBe(bubbles);
  });

  it("returns the same array reference when nothing is pending (memo stability)", () => {
    const bubbles = [userBubble("u1"), assistantText("a1")];
    expect(stripPendingElicitations(bubbles)).toBe(bubbles);
  });

  it("clones only the affected bubble and keeps other references intact", () => {
    const a1 = assistantText("a1");
    const a2 = assistantWith("a2", [elicitItem("e2", "pending")]);
    const stripped = stripPendingElicitations([a1, a2]);
    expect(stripped[0]).toBe(a1);
    expect(stripped[1]).not.toBe(a2);
    expect((stripped[1] as Extract<Bubble, { kind: "assistant" }>).items).toEqual([]);
  });
});

// ── sub-agent routing chip gate ─────────────────────────────────────────────

// Routing-decision chip bubble at some scope, e.g. an in-harness Task spawn.
const routingChip = (id: string, scope?: RoutingScope): Bubble => ({
  kind: "routing_decision",
  itemId: id,
  model: "databricks-claude-haiku-4-5",
  applied: true,
  rationale: "cheap lookup",
  ...(scope !== undefined && { routing: { scope } }),
});
const chipIds = (bubbles: Bubble[]): string[] =>
  bubbles.filter((b) => b.kind === "routing_decision").map((b) => b.itemId);

describe("stripGatedSubagentRoutingChips", () => {
  it("shows the spawn chips when the session turned sub-agent routing on", () => {
    const bubbles = [userBubble("u1"), routingChip("rd_sub", "native_subagent")];
    expect(stripGatedSubagentRoutingChips(bubbles, "on")).toBe(bubbles);
  });

  it("hides spawn chips on an unset switch but keeps the session's own decisions", () => {
    // An unset switch means the spawns were not routed, so a per-spawn chip
    // would describe a pick that never happened. The session's own session/turn
    // verdicts (and legacy rows with no scope) still belong on screen.
    const bubbles = [
      routingChip("rd_session", "session"),
      routingChip("rd_turn", "turn"),
      routingChip("rd_legacy"),
      routingChip("rd_child", "child_session"),
      userBubble("u1"),
      routingChip("rd_sub", "native_subagent"),
      assistantText("a1"),
    ];
    const shown = stripGatedSubagentRoutingChips(bubbles, null);
    expect(chipIds(shown)).toEqual(["rd_session", "rd_turn", "rd_legacy", "rd_child"]);
    // Everything else keeps its place and its reference (BubbleView's memo).
    expect(bubbleIds(shown)).toEqual([
      "rd_session",
      "rd_turn",
      "rd_legacy",
      "rd_child",
      "u1",
      "a1",
    ]);
  });

  it("hides spawn chips on an explicit off", () => {
    const bubbles = [routingChip("rd_sub", "native_subagent")];
    expect(stripGatedSubagentRoutingChips(bubbles, "off")).toEqual([]);
  });

  it("returns the same array reference when there is nothing to hide", () => {
    const bubbles = [userBubble("u1"), routingChip("rd_session", "session")];
    expect(stripGatedSubagentRoutingChips(bubbles, null)).toBe(bubbles);
  });
});

// ── computeIsWorking ───────────────────────────────────────────────────────

describe("computeIsWorking", () => {
  // The shimmer tracks the server session status 1:1 with the badge — there
  // are no optimistic inputs (no outstandingSends / pendingCount bridges).
  it("idle → false", () => {
    expect(computeIsWorking("idle")).toBe(false);
  });

  it("server says running → true", () => {
    expect(computeIsWorking("running")).toBe(true);
  });

  it("server says waiting (parked on async work) → true", () => {
    expect(computeIsWorking("waiting")).toBe(true);
  });

  it("failed → false", () => {
    expect(computeIsWorking("failed")).toBe(false);
  });
});

// ── computeShowsWorking (main chat display) ─────────────────────────────────

describe("computeShowsWorking", () => {
  const opts = (
    overrides: Partial<Parameters<typeof computeShowsWorking>[1]> = {},
  ): Parameters<typeof computeShowsWorking>[1] => ({
    hasPendingElicitation: false,
    runnerOnline: true,
    ...overrides,
  });

  it("parent idle stays idle in the main chat", () => {
    // Busy children are surfaced by the sidebar/Agents rail, not by the
    // main chat's "Working…" shimmer.
    expect(computeShowsWorking("idle", opts())).toBe(false);
  });

  it("parent running → working", () => {
    expect(computeShowsWorking("running", opts())).toBe(true);
  });

  it("parent waiting (parked on async) → working", () => {
    expect(computeShowsWorking("waiting", opts())).toBe(true);
  });

  it("parent failed → idle", () => {
    expect(computeShowsWorking("failed", opts())).toBe(false);
  });

  it("a pending elicitation suppresses the indicator", () => {
    // The elicitation prompt owns the in-progress slot — same suppression
    // the parent's own shimmer already applies.
    expect(computeShowsWorking("running", opts({ hasPendingElicitation: true }))).toBe(false);
  });

  it("live running/waiting status wins over a stale offline poll", () => {
    // The `/health` poll reads stale-offline during the runner's connect
    // window on a fresh session's first turn (10s poll cadence). A session
    // actively reporting running/waiting cannot have an offline runner, so its
    // live status must keep the indicator lit rather than being suppressed by
    // the lagging poll.
    expect(computeShowsWorking("running", opts({ runnerOnline: false }))).toBe(true);
    expect(computeShowsWorking("waiting", opts({ runnerOnline: false }))).toBe(true);
  });

  it("unresolved runner health does not suppress active parent work", () => {
    expect(computeShowsWorking("running", opts({ runnerOnline: undefined }))).toBe(true);
    expect(computeShowsWorking("waiting", opts({ runnerOnline: undefined }))).toBe(true);
  });

  it("background shells keep the indicator lit after the turn settles to idle", () => {
    // A claude-native turn ends at `idle` (the PTY-activity watcher's edge)
    // even while background shells run. The shell count keeps the indicator
    // visible so "N background tasks still running" stays on screen.
    expect(computeShowsWorking("idle", opts({ backgroundTaskCount: 1 }))).toBe(true);
  });

  it("a zero shell count at idle stays idle", () => {
    expect(computeShowsWorking("idle", opts({ backgroundTaskCount: 0 }))).toBe(false);
  });

  it("a known-offline runner suppresses the indicator for an idle session with background shells", () => {
    // For a session that is NOT actively working, known-offline beats a stale
    // shell count: a dead session must not keep spinning on a background tally.
    // (An actively running/waiting session is handled above — its live status
    // wins over the offline poll.)
    expect(computeShowsWorking("idle", opts({ runnerOnline: false, backgroundTaskCount: 2 }))).toBe(
      false,
    );
  });

  it("counts only input this tab sent to a native terminal as awaiting pickup", () => {
    // A claude-native send's response completes once the message reaches the terminal,
    // ~200ms before the agent reports running; the indicator must not drop in between.
    const sent = { tempId: "pend_1", content: [], createdAtS: 1_700_000_000 };
    const replayed = { tempId: "pi_1", content: [] };
    expect(hasSentNativeInputPending(true, [sent])).toBe(true);
    expect(hasSentNativeInputPending(false, [sent])).toBe(false);
    // Snapshot-replayed input may wait on an offline runner; it doesn't count.
    expect(hasSentNativeInputPending(true, [replayed])).toBe(false);
    expect(
      hasSentNativeInputPending(true, [{ ...sent, initialDraft: { text: "hi", files: [] } }]),
    ).toBe(false);
  });

  describe("useWorkingSignals", () => {
    beforeEach(() => vi.useFakeTimers());
    afterEach(() => vi.useRealTimers());
    const signals = (overrides: Partial<Parameters<typeof useWorkingSignals>[0]> = {}) => ({
      status: "idle" as const,
      sessionStatus: "idle" as const,
      hasPendingInitialMessage: false,
      nativeInputPending: false,
      conversationId: "conv-a",
      ...overrides,
    });

    it("keeps Working lit for a first message held past the terminal's ready idle", () => {
      const { result } = renderHook(() =>
        useWorkingSignals(signals({ hasPendingInitialMessage: true })),
      );
      expect(result.current.indicatorSendInFlight).toBe(true);
    });

    it("lights Working, not Stop, while a native agent picks up input, for at most 3s", () => {
      const { result, rerender } = renderHook((props) => useWorkingSignals(props), {
        initialProps: signals({ nativeInputPending: true }),
      });
      expect(result.current).toEqual({ isWorking: false, indicatorSendInFlight: true });
      act(() => vi.advanceTimersByTime(3_000));
      expect(result.current.indicatorSendInFlight).toBe(false);

      // Another session's pickup gets its own window.
      rerender(signals({ nativeInputPending: true, conversationId: "conv-b" }));
      expect(result.current.indicatorSendInFlight).toBe(true);
    });
  });

  it("an in-flight local send lights the indicator before any server edge", () => {
    // Pressing Enter sets chatStore.status = "streaming" synchronously, while
    // `sessionStatus` stays `idle` until the server publishes `running` (for
    // claude-native, until the status file's next poll). The sidebar row
    // already lights up off this flag, so the chat pane must too or the two
    // disagree for the whole dispatch round-trip.
    expect(computeShowsWorking("idle", opts({ localSendInFlight: true }))).toBe(true);
  });

  it("an in-flight local send survives a stale offline poll", () => {
    // Sending to an asleep runner relaunches it; `/health` reads stale-offline
    // during that window (10s cadence). The user dispatched, so the indicator
    // must not be suppressed — same reasoning as live running/waiting above.
    expect(
      computeShowsWorking("idle", opts({ localSendInFlight: true, runnerOnline: false })),
    ).toBe(true);
  });

  it("a managed-sandbox spin-up yields the slot to its stage cue", () => {
    // ChatPage suppresses the optimistic Working indicator only while a
    // managed sandbox is reporting a more specific launch stage.
    expect(computeShowsWorking("idle", opts({ localSendInFlight: false }))).toBe(false);
  });

  it("a server-confirmed running still wins during a spin-up", () => {
    // Once the harness reports work the spin-up cue has self-gated to null, so
    // suppressing the shimmer too would leave the turn with no indicator at all.
    // `localSendInFlight` is the only thing the spin-up gate touches.
    expect(computeShowsWorking("running", opts({ localSendInFlight: false }))).toBe(true);
  });

  it("a pending elicitation still outranks an in-flight local send", () => {
    // The elicitation prompt owns the in-progress slot; the two must never
    // stack, so the suppression applies regardless of how the work was
    // signalled.
    expect(
      computeShowsWorking("idle", opts({ localSendInFlight: true, hasPendingElicitation: true })),
    ).toBe(false);
  });

  it("no local send in flight leaves an idle session idle", () => {
    // The flag is opt-in: a cross-client or TUI-typed turn sets no local
    // status here, so an idle session with no send stays dark.
    expect(computeShowsWorking("idle", opts({ localSendInFlight: false }))).toBe(false);
  });
});

// ── shouldShowWorkingIndicator ──────────────────────────────────────────────

describe("shouldShowWorkingIndicator", () => {
  it("shows Working for a running main session with no hydrated bubbles", () => {
    // Full-page reload can restore the server `running` status before any
    // committed item or pending input has been rebuilt into a bubble. The
    // indicator must still stay visible for the main polly/custom-agent turn.
    expect(shouldShowWorkingIndicator(true, [])).toBe(true);
  });

  it("stays hidden for an empty idle session", () => {
    // Idle empty sessions should show the normal new-chat empty state, not the
    // busy indicator.
    expect(shouldShowWorkingIndicator(false, [])).toBe(false);
  });

  it("keeps Working visible while a streaming assistant bubble renders (always-on)", () => {
    // Always-on: the indicator no longer hides when content starts arriving.
    // It stays lit for the whole turn so a long tool run or reasoning gap
    // never looks stalled.
    const bubbles: Bubble[] = [
      {
        kind: "assistant",
        responseId: "resp_live",
        stableId: "resp_live",
        lifecycle: "streaming",
        error: null,
        items: [{ kind: "text", itemId: null, text: "partial", final: false }],
      },
    ];

    expect(shouldShowWorkingIndicator(true, bubbles)).toBe(true);
  });

  it("suppresses Working when a compaction loading bubble owns the active slot", () => {
    // Compaction loading already renders the busy state, so the standalone
    // Working indicator would be duplicate progress UI.
    expect(
      shouldShowWorkingIndicator(true, [{ kind: "compaction_loading", itemId: "cmp_1" }]),
    ).toBe(false);
  });

  it("suppresses Working only when compaction is the LAST bubble", () => {
    // The compaction guard is trailing-bubble-only: a streaming assistant
    // after an earlier compaction spinner keeps Working lit.
    const bubbles: Bubble[] = [
      { kind: "compaction_loading", itemId: "cmp_1" },
      {
        kind: "assistant",
        responseId: "resp_live",
        stableId: "resp_live",
        lifecycle: "streaming",
        error: null,
        items: [{ kind: "text", itemId: null, text: "partial", final: false }],
      },
    ];

    expect(shouldShowWorkingIndicator(true, bubbles)).toBe(true);
  });
});

// ── workingIndicatorLabel ───────────────────────────────────────────────────

describe("workingIndicatorLabel — parked on a dialog", () => {
  it("names what the agent is waiting on beside a chat card that can answer it", () => {
    expect(workingIndicatorLabel(0, "permission prompt", { answerableInChat: true })).toBe(
      "Blocked on: permission prompt",
    );
  });

  it("says a permission prompt with no chat card needs approval in the terminal", () => {
    expect(workingIndicatorLabel(0, "permission prompt")).toBe(
      "Waiting for your approval in the agent's terminal.",
    );
    expect(workingIndicatorLabel(0, "permission prompt", { terminalView: true })).toBe(
      "Waiting for your approval in the agent's terminal. Open the Terminal view to respond.",
    );
  });

  it("names other terminal-only block reasons", () => {
    expect(workingIndicatorLabel(0, "input needed")).toBe(
      "Waiting for you in the agent's terminal (input needed).",
    );
  });

  it("outranks the rotation", () => {
    // Being blocked on the user is the one state that needs an action, and the
    // dialog may exist only in the terminal tab — so it must not be buried
    // under a rotating "Cooking…".
    const label = workingIndicatorLabel(2, "dialog open");
    expect(WORKING_MESSAGES).not.toContain(label);
  });

  it("points the user at the terminal for a dialog open", () => {
    // "dialog open" means the agent is waiting on a dialog that lives only in
    // the terminal tab. A bare "Blocked on: dialog open" leaves the user with
    // no idea where to respond, so the label must guide them to the terminal.
    expect(workingIndicatorLabel(2, "dialog open")).toMatch(/terminal/i);
  });

  it("tentatively points at the terminal when a hidden prompt replaced its input box", () => {
    expect(workingIndicatorLabel(0, TERMINAL_PROMPT_BLOCKED_ON)).toBe(
      "Something in the agent's terminal may need your input.",
    );
    expect(
      workingIndicatorLabel(0, TERMINAL_PROMPT_BLOCKED_ON, {
        terminalView: true,
        answerableInChat: true,
      }),
    ).toBe(
      "Something in the agent's terminal may need your input. Open the Terminal view to check.",
    );
  });

  it("falls back to the normal label when not parked", () => {
    expect(workingIndicatorLabel(0, null)).toBe("Working…");
  });
});

describe("workingIndicatorLabel", () => {
  it("shows the plain Working label at the first tick", () => {
    expect(workingIndicatorLabel(0)).toBe("Working…");
  });

  it("does not report background tasks — the pill owns that count", () => {
    // The shimmer is the working indicator; the background-task tally lives in
    // BackgroundTaskPill, so the label never mentions it regardless of tick.
    expect(workingIndicatorLabel(0)).toBe("Working…");
    expect(workingIndicatorLabel(5)).toBe(WORKING_MESSAGES[5 % WORKING_MESSAGES.length]);
  });

  it("pins the first rotation message to 'Working…'", () => {
    // A fresh tick and the default arg both land on index 0, so this label
    // must stay "Working…".
    expect(WORKING_MESSAGES[0]).toBe("Working…");
    expect(workingIndicatorLabel(0)).toBe("Working…");
  });

  it("rotates through the message pool by tick", () => {
    expect(workingIndicatorLabel(1)).toBe(WORKING_MESSAGES[1]);
    expect(workingIndicatorLabel(2)).toBe(WORKING_MESSAGES[2]);
  });

  it("wraps the rotation modulo the pool length", () => {
    expect(workingIndicatorLabel(WORKING_MESSAGES.length)).toBe("Working…");
    expect(workingIndicatorLabel(WORKING_MESSAGES.length + 1)).toBe(WORKING_MESSAGES[1]);
  });
});

// ── isBackgroundTasksOnly ───────────────────────────────────────────────────

describe("isBackgroundTasksOnly", () => {
  it("is true only once the turn ends with background tasks and nothing blocked", () => {
    // Turn over (not working) + shells linger → the pill owns the state.
    expect(isBackgroundTasksOnly(2, null, false)).toBe(true);
    expect(isBackgroundTasksOnly(0, null, false)).toBe(false);
  });

  it("yields while the turn is still active so the shimmer shows too", () => {
    // running/waiting or a local send in flight: the agent's turn is live, so
    // the "Working…" shimmer wins and the pill sits alongside it.
    expect(isBackgroundTasksOnly(2, null, true)).toBe(false);
  });

  it("yields to a parked dialog so the shimmer still shouts", () => {
    // blockedOn needs an action; it must never sit as a quiet pill.
    expect(isBackgroundTasksOnly(2, "permission prompt", false)).toBe(false);
  });
});

// ── subAgentComposerLabel ───────────────────────────────────────────────────

describe("subAgentComposerLabel", () => {
  /** Build the minimal session shape the helper reads. */
  const mkSession = (
    over: Partial<Parameters<typeof subAgentComposerLabel>[0] & object> = {},
  ): Parameters<typeof subAgentComposerLabel>[0] => ({
    parentSessionId: "conv_parent",
    title: null,
    subAgentName: null,
    agentName: null,
    ...over,
  });

  it("returns null for a top-level session (no parent)", () => {
    // No parent → not a sub-agent → no tray.
    expect(subAgentComposerLabel(mkSession({ parentSessionId: null }))).toBeNull();
  });

  it("returns null when no snapshot is loaded", () => {
    expect(subAgentComposerLabel(null)).toBeNull();
  });

  it("uses the title suffix after the first colon (spawn-seeded title)", () => {
    expect(
      subAgentComposerLabel(mkSession({ title: "claude_code:check-account-eligibility" })),
    ).toBe("check-account-eligibility");
  });

  it("keeps a colon inside the instance-name suffix", () => {
    // Only the first ":" separates tool from name; later colons belong to it.
    expect(subAgentComposerLabel(mkSession({ title: "researcher:auth:v2" }))).toBe("auth:v2");
  });

  it("shows the Codex nickname label instead of the thread-UUID title suffix", () => {
    // A Codex /side child titles as "codex-native-ui-subagent:<uuid>"; the tray
    // must show the friendly nickname, never the raw thread UUID.
    expect(
      subAgentComposerLabel(
        mkSession({
          title: "codex-native-ui-subagent:01a0a211-5fa2-7922-8b5b-503d8c3dc1a1",
          subAgentName: "Codex",
          labels: {
            "omnigent.wrapper": "codex-native-ui-subagent",
            "omnigent.codex_native.agent_nickname": "Side chat",
          },
        }),
      ),
    ).toBe("Side chat");
  });

  it("strips the user-added 'ui:' sentinel before taking the suffix", () => {
    expect(subAgentComposerLabel(mkSession({ title: "ui:claude_code:my-task" }))).toBe("my-task");
  });

  it("returns the bare title when it has no colon", () => {
    expect(subAgentComposerLabel(mkSession({ title: "check-account-eligibility" }))).toBe(
      "check-account-eligibility",
    );
  });

  it("falls back to the sub-agent type when the title is unset", () => {
    expect(subAgentComposerLabel(mkSession({ title: null, subAgentName: "claude_code" }))).toBe(
      "claude_code",
    );
  });

  it("falls back to a generic label when every name field is null", () => {
    // Degenerate snapshot — the tray still needs something to render.
    expect(subAgentComposerLabel(mkSession())).toBe("sub-agent");
  });

  it("prefers the Task description for a Claude Code sub-agent", () => {
    // Its title's suffix is an opaque hex id, so the title-split rule
    // would put "a09d1dd1d8dbc0151" in the tray.
    expect(
      subAgentComposerLabel(
        mkSession({
          title: "general-purpose:a09d1dd1d8dbc0151",
          subAgentName: "general-purpose",
          labels: {
            "omnigent.wrapper": "claude-code-native-ui-subagent",
            "omnigent.claude_native.description": "wave-worker-696",
          },
        }),
      ),
    ).toBe("wave-worker-696");
  });

  it("uses the bare agent name for a description-less namespaced Claude sub-agent", () => {
    // "rpw-published:debug-lead" carries its own colon, so splitting the
    // title on the first one left the id half showing.
    expect(
      subAgentComposerLabel(
        mkSession({
          title: "rpw-published:debug-lead:a361e6a6aa05689cb",
          subAgentName: "rpw-published:debug-lead",
          labels: { "omnigent.wrapper": "claude-code-native-ui-subagent" },
        }),
      ),
    ).toBe("debug-lead");
  });
});

// ── containsMarkdownTable ──────────────────────────────────────────────────

describe("containsMarkdownTable", () => {
  it("detects markdown tables in assistant text", () => {
    const items: RenderItem[] = [
      {
        kind: "text",
        itemId: "i1",
        text: "| Name | Value |\n| --- | --- |\n| Alpha | 1 |",
        final: true,
      },
    ];
    expect(containsMarkdownTable(items)).toBe(true);
  });

  it("does not treat ordinary pipe text as a table", () => {
    const items: RenderItem[] = [
      {
        kind: "text",
        itemId: "i1",
        text: "Use `cmd | grep foo` in a shell.",
        final: true,
      },
    ];
    expect(containsMarkdownTable(items)).toBe(false);
  });
});

// ── collectBubbleMarkdown ──────────────────────────────────────────────────

// Minimal ToolExecution fixture — only the fields collectBubbleMarkdown
// cares about (none; tool items are filtered out).
const TOOL_EXECUTION: ToolExecution = {
  name: "bash",
  callId: "c1",
  arguments: {},
  argsSummary: "bash",
  agentName: "agent",
  executedBy: "server",
  output: null,
};

describe("collectBubbleMarkdown", () => {
  it("returns empty string when there are no text items", () => {
    const items: RenderItem[] = [
      {
        kind: "tool",
        itemId: null,
        execution: TOOL_EXECUTION,
        output: "ok",
        state: "output-available",
        startedAt: null,
        duration: undefined,
      },
    ];
    // Empty string is falsy — the copy button should not appear
    expect(collectBubbleMarkdown(items)).toBe("");
  });

  it("returns the text of a single text item", () => {
    const items: RenderItem[] = [{ kind: "text", itemId: "i1", text: "Hello world", final: true }];
    expect(collectBubbleMarkdown(items)).toBe("Hello world");
  });

  it("joins multiple text items with two newlines between them", () => {
    const items: RenderItem[] = [
      { kind: "text", itemId: "i1", text: "First paragraph", final: true },
      { kind: "text", itemId: "i2", text: "Second paragraph", final: true },
    ];
    // Two newlines between blocks matches standard markdown paragraph separation.
    // Changing join("\n\n") to join("\n") would break this.
    expect(collectBubbleMarkdown(items)).toBe("First paragraph\n\nSecond paragraph");
  });

  it("excludes tool, reasoning, and error items from the copy text", () => {
    const items: RenderItem[] = [
      { kind: "text", itemId: "i1", text: "Before tool", final: true },
      {
        kind: "tool",
        itemId: "t1",
        execution: TOOL_EXECUTION,
        output: "result",
        state: "output-available",
        startedAt: null,
        duration: undefined,
      },
      {
        kind: "reasoning",
        itemId: "r1",
        text: "thinking…",
        duration: undefined,
      },
      { kind: "text", itemId: "i2", text: "After tool", final: true },
    ];
    // Only the two text items should appear; tool output and reasoning
    // are not part of the shareable prose.
    expect(collectBubbleMarkdown(items)).toBe("Before tool\n\nAfter tool");
  });

  it("trims leading and trailing whitespace from the assembled result", () => {
    const items: RenderItem[] = [
      { kind: "text", itemId: "i1", text: "  \n  trimmed  \n  ", final: true },
    ];
    // trim() ensures copy content doesn't start/end with blank lines
    expect(collectBubbleMarkdown(items)).toBe("trimmed");
  });
});

// ── Slash command map (skills + built-ins) ────────────────────────────

describe("vendorCommandsForSession", () => {
  it("offers the harness's declared commands except names an offered built-in answers", () => {
    const declared = { "/init": "Initialize CLAUDE.md", "/compact": "Vendor compact" };
    expect(vendorCommandsForSession(declared, { "/compact": "Compact" })).toEqual({
      "/init": "Initialize CLAUDE.md",
    });
    expect(vendorCommandsForSession(declared, {})).toEqual(declared);
  });

  it("offers nothing for a harness that declares no commands", () => {
    expect(vendorCommandsForSession(undefined, {})).toEqual({});
  });

  it("adds the discovered CLI commands after the declared ones", () => {
    const discovered = [
      { name: "deploy", description: "Deploy it", kind: "command" as const },
      { name: "init", description: "Project init", kind: "command" as const },
      { name: "compact", description: "Shadowed", kind: "command" as const },
    ];
    expect(
      vendorCommandsForSession(
        { "/init": "Initialize CLAUDE.md" },
        { "/compact": "Compact" },
        discovered,
      ),
    ).toEqual({ "/init": "Initialize CLAUDE.md", "/deploy": "Deploy it" });
  });
});

describe("composer /clear and /rewind gating", () => {
  const info = (overrides: Partial<ServerInfo>) => ({ ...FALLBACK_SERVER_INFO, ...overrides });

  it.each([
    ["claude-native", true],
    ["codex-native", true],
    ["claude-sdk", false],
    ["openai-agents", false],
    [null, false],
  ] as const)(
    "offers native /clear for %s when the server lists the control",
    (harness, offered) => {
      expect(composerOffersClear(harness, info({ session_event_types: ["clear"] }))).toBe(offered);
      expect(composerOffersClear(harness, info({ session_event_types: ["message"] }))).toBe(false);
      expect(composerOffersClear(harness, "loading")).toBe(false);
    },
  );

  it("offers claude-sdk /clear only when the server continues it in a new session", () => {
    const sdkClear = info({ session_event_types: ["clear"], session_claude_sdk_clear: true });
    expect(composerOffersClear("claude-sdk", sdkClear)).toBe(true);
    expect(composerOffersClear("openai-agents", sdkClear)).toBe(false);
    // An older server lists "clear" for native sessions only.
    expect(composerOffersClear("claude-sdk", info({ session_event_types: ["clear"] }))).toBe(false);
  });

  it.each([
    ["claude-sdk", true],
    ["claude-native", true],
    ["codex-native", false],
    ["openai-agents", false],
  ] as const)("offers /rewind for %s when the server has the endpoint", (harness, offered) => {
    expect(composerOffersRewind(harness, info({ session_rewind: true }))).toBe(offered);
    expect(composerOffersRewind(harness, info({}))).toBe(false);
    expect(composerOffersRewind(harness, "loading")).toBe(false);
  });
});

describe("composer /loop gating", () => {
  const info = (overrides: Partial<ServerInfo>) => ({ ...FALLBACK_SERVER_INFO, ...overrides });
  const topLevel = { parentSessionId: null, labels: {} };

  it.each([
    ["claude-native", true],
    ["claude-sdk", true],
    ["codex-native", true],
    ["codex", true],
    ["pi-native", false],
    ["openai-agents", false],
    [null, false],
  ] as const)("offers /loop for %s when the server manages loops", (harness, offered) => {
    const manages = info({ session_timers: true, session_loops: true });
    expect(composerOffersLoop(harness, manages, topLevel)).toBe(offered);
  });

  it("needs the server to manage loops, not merely save timers", () => {
    // An older server saves timers but can't replace or stop a loop.
    expect(composerOffersLoop("claude-sdk", info({ session_timers: true }), topLevel)).toBe(false);
    // Loops already running still stop once saving timers is turned off.
    expect(composerOffersLoop("claude-sdk", info({ session_loops: true }), topLevel)).toBe(true);
    expect(composerOffersLoop("claude-sdk", "loading", topLevel)).toBe(false);
  });

  it("withholds /loop from a sub-agent's session and a side chat, whose timers aren't saved", () => {
    const saves = info({ session_timers: true, session_loops: true });
    expect(composerOffersLoop("claude-sdk", saves, { parentSessionId: "conv_parent" })).toBe(false);
    expect(composerOffersLoop("claude-sdk", saves, { labels: { "omnigent.side_chat": "1" } })).toBe(
      false,
    );
    // The session snapshot may still be loading; the server confirms on arm.
    expect(composerOffersLoop("claude-sdk", saves, null)).toBe(true);
  });
});

describe("buildSlashCommandMap", () => {
  const gatedOffByDefault = [
    "/btw",
    "/side",
    "/mcp",
    "/clear",
    "/permissions",
    "/rewind",
    "/goal",
    "/loop",
  ];

  it("returns the built-ins unchanged when no skills are loaded", () => {
    const map = buildSlashCommandMap([], true, true);
    // Insertion-order: built-ins come from the static record verbatim.
    // Session- and harness-specific commands are gated off by default.
    expect(Object.keys(map)).toEqual(
      Object.keys(BUILTIN_SLASH_COMMANDS).filter((name) => !gatedOffByDefault.includes(name)),
    );
    // Spot-check a built-in description survives the spread.
    expect(map["/help"]).toBe(BUILTIN_SLASH_COMMANDS["/help"]);
  });

  it("includes /permissions only when showPermissions is true (codex-native)", () => {
    expect(buildSlashCommandMap([], true, true)["/permissions"]).toBeUndefined();
    expect(
      buildSlashCommandMap([], true, true, true, false, false, "/", false, false, false, true)[
        "/permissions"
      ],
    ).toBe(BUILTIN_SLASH_COMMANDS["/permissions"]);
  });

  it("includes /side only when showSide is true (codex-native)", () => {
    // Off by default and when explicitly false — /side is a codex-native
    // built-in, so it must not leak into other harnesses' menus.
    expect(buildSlashCommandMap([], true, true)["/side"]).toBeUndefined();
    expect(buildSlashCommandMap([], true, true, true, false, false)["/side"]).toBeUndefined();
    expect(buildSlashCommandMap([], true, true, true, false, true)["/side"]).toBe(
      BUILTIN_SLASH_COMMANDS["/side"],
    );
  });

  it("includes /clear only when showClear is true (native terminals)", () => {
    expect(buildSlashCommandMap([], true, true)["/clear"]).toBeUndefined();
    expect(
      buildSlashCommandMap([], true, true, true, false, false, "/", false, false, true)["/clear"],
    ).toBe(BUILTIN_SLASH_COMMANDS["/clear"]);
  });

  it("includes /rewind only when showRewind is true", () => {
    expect(buildSlashCommandMap([], true, true)["/rewind"]).toBeUndefined();
    expect(
      buildSlashCommandMap(
        [],
        true,
        true,
        true,
        false,
        false,
        "/",
        false,
        false,
        false,
        false,
        true,
      )["/rewind"],
    ).toBe(BUILTIN_SLASH_COMMANDS["/rewind"]);
    // The /permissions slot right before it doesn't turn on /rewind.
    expect(
      buildSlashCommandMap([], true, true, true, false, false, "/", false, false, false, true)[
        "/rewind"
      ],
    ).toBeUndefined();
  });

  it("includes /btw only when showBtw is true (claude-native)", () => {
    // Off by default and when explicitly false.
    expect(buildSlashCommandMap([], true, true)["/btw"]).toBeUndefined();
    expect(buildSlashCommandMap([], true, true, true, false)["/btw"]).toBeUndefined();
    // On when the session is claude-native.
    expect(buildSlashCommandMap([], true, true, true, true)["/btw"]).toBe(
      BUILTIN_SLASH_COMMANDS["/btw"],
    );
  });

  it("includes /mcp only for a started session", () => {
    expect(buildSlashCommandMap([], true, true)["/mcp"]).toBeUndefined();
    expect(buildSlashCommandMap([], true, true, true, false, false, "/", false, true)["/mcp"]).toBe(
      BUILTIN_SLASH_COMMANDS["/mcp"],
    );
  });

  it("omits /effort when effort controls are hidden", () => {
    const map = buildSlashCommandMap([], false, true);

    expect(map["/effort"]).toBeUndefined();
    expect(map["/compact"]).toBe(BUILTIN_SLASH_COMMANDS["/compact"]);
  });

  it("includes /model only when model override is supported", () => {
    // showModel=true → /model present (in-process harness, override
    // honored per turn). showModel=false → omitted (native-terminal
    // sessions: codex pins at launch, claude-native uses the picker).
    expect(buildSlashCommandMap([], true, true)["/model"]).toBe(BUILTIN_SLASH_COMMANDS["/model"]);
    expect(buildSlashCommandMap([], true, false)["/model"]).toBeUndefined();
    // Gating /model must not disturb the other built-ins.
    expect(buildSlashCommandMap([], true, false)["/compact"]).toBe(
      BUILTIN_SLASH_COMMANDS["/compact"],
    );
  });

  it("omits /compact when showCompact is false", () => {
    const map = buildSlashCommandMap([], true, true, false);
    expect(map["/compact"]).toBeUndefined();
    expect(map["/effort"]).toBe(BUILTIN_SLASH_COMMANDS["/effort"]);
    expect(map["/help"]).toBe(BUILTIN_SLASH_COMMANDS["/help"]);
  });

  it("includes /compact by default and when showCompact is true", () => {
    // Default (no showCompact arg) → included for backward compat.
    expect(buildSlashCommandMap([], true, true)["/compact"]).toBe(
      BUILTIN_SLASH_COMMANDS["/compact"],
    );
    // Explicit true → included.
    expect(buildSlashCommandMap([], true, true, true)["/compact"]).toBe(
      BUILTIN_SLASH_COMMANDS["/compact"],
    );
  });

  it("appends each skill as /<name> after the built-ins", () => {
    const map = buildSlashCommandMap(
      [
        { name: "triage-issues", description: "Triage issues." },
        { name: "mlflow-bug", description: "File an MLflow bug." },
      ],
      true,
      true,
    );
    // Built-ins first, then skills in their input order — the menu
    // surfaces built-ins above user skills. Session- and harness-specific commands are gated off.
    expect(Object.keys(map)).toEqual([
      ...Object.keys(BUILTIN_SLASH_COMMANDS).filter((name) => !gatedOffByDefault.includes(name)),
      "/triage-issues",
      "/mlflow-bug",
    ]);
    expect(map["/triage-issues"]).toBe("Triage issues.");
    expect(map["/mlflow-bug"]).toBe("File an MLflow bug.");
  });

  it("matches skills via the shared substring matcher the menu uses", () => {
    const map = buildSlashCommandMap(
      [
        {
          name: "superpowers:using-superpowers",
          description: "Establishes how to find and use skills",
        },
        { name: "mlflow-bug", description: "File an MLflow bug." },
      ],
      true,
      true,
    );
    // A namespaced skill is found by its leaf name — the exact bug this fixes.
    const matches = Object.keys(map).filter((name) =>
      slashCommandMatches(name, "using-superpowers"),
    );
    expect(matches).toEqual(["/superpowers:using-superpowers"]);
  });
});

describe("buildSlashCommandWithArgsSet", () => {
  it("includes /loop only when the session offers it, so selecting it fills the interval", () => {
    expect(buildSlashCommandWithArgsSet([], false, false, false, false, "/", true)).toEqual(
      new Set(["/loop"]),
    );
    expect(buildSlashCommandWithArgsSet([], false, false, false, false, "/").has("/loop")).toBe(
      false,
    );
  });

  it("includes /effort even when no skills are loaded", () => {
    const s = buildSlashCommandWithArgsSet([], true, false);
    // ``/effort`` is the built-in that requires an arg; selecting it
    // from the menu fills "``/effort ``" rather than executing.
    expect(s.has("/effort")).toBe(true);
    expect(s.size).toBe(1);
  });

  it("omits /effort when effort controls are hidden", () => {
    const s = buildSlashCommandWithArgsSet([], false, false);

    expect(s.has("/effort")).toBe(false);
    // No arg-fill commands remain when effort is hidden and no skills are loaded.
    expect(s.size).toBe(0);
  });

  it("includes /model as an arg-fill command only when model override is supported", () => {
    // showModel toggles /model independently of /effort: each built-in
    // is gated on its own capability flag.
    expect(buildSlashCommandWithArgsSet([], false, true).has("/model")).toBe(true);
    expect(buildSlashCommandWithArgsSet([], false, true).size).toBe(1);
    expect(buildSlashCommandWithArgsSet([], false, false).has("/model")).toBe(false);
  });

  it("treats every skill as args-fill so the user can append context", () => {
    const s = buildSlashCommandWithArgsSet(
      [{ name: "triage-issues", description: "Triage issues." }],
      true,
      false,
    );
    // Skills are never auto-executed — they're sent as messages and
    // the harness dispatches them, so menu select should always fill.
    expect(s.has("/triage-issues")).toBe(true);
    expect(s.has("/effort")).toBe(true);
  });
});

describe("dispatchInitialPrompt", () => {
  // The wire-shape fork for the landing composer's first message. The
  // skill branch is what makes "/review-pr 123" typed on the landing page
  // actually invoke the skill — if it regresses to the plain path, the
  // agent receives literal "/review-pr 123" text and the skill never runs
  // (the original bug).
  it("posts a matched skill invocation as a slash_command, not a plain message", () => {
    const send = vi.fn().mockResolvedValue(undefined);
    const sendSlashCommand = vi.fn().mockResolvedValue(undefined);
    dispatchInitialPrompt(
      {
        text: "/review-pr 123 focus on auth",
        skill: { name: "review-pr", args: "123 focus on auth" },
      },
      "ag_abc123",
      send,
      sendSlashCommand,
    );
    // Name (no leading slash) + raw args reach the slash_command path —
    // the exact values the server's skill lookup and the runner's
    // SKILL.md resolution key off.
    expect(sendSlashCommand).toHaveBeenCalledWith("review-pr", "123 focus on auth", "ag_abc123");
    // The plain path must NOT also fire — a double-send would deliver the
    // literal "/name" text alongside the skill invocation.
    expect(send).not.toHaveBeenCalled();
  });

  it("posts plain text (no matched skill) as a regular message", () => {
    const send = vi.fn().mockResolvedValue(undefined);
    const sendSlashCommand = vi.fn().mockResolvedValue(undefined);
    dispatchInitialPrompt(
      { text: "read the README", skill: null },
      "ag_abc123",
      send,
      sendSlashCommand,
    );
    // Full text verbatim, no files. This is also the path for native
    // terminal sessions and unknown "/typo" commands (skill stays null).
    expect(send).toHaveBeenCalledWith("read the README", "ag_abc123", []);
    expect(sendSlashCommand).not.toHaveBeenCalled();
  });

  it("carries landing attachments through the plain-message path", () => {
    const send = vi.fn().mockResolvedValue(undefined);
    const sendSlashCommand = vi.fn().mockResolvedValue(undefined);
    const file = new File(["x"], "diagram.png", { type: "image/png" });
    dispatchInitialPrompt(
      { text: "what is this?", skill: null, files: [file] },
      "ag_abc123",
      send,
      sendSlashCommand,
    );
    // The exact File objects picked on the landing screen reach send() —
    // an empty array here means first-message attachments silently vanish.
    expect(send).toHaveBeenCalledWith("what is this?", "ag_abc123", [file]);
  });

  it("dispatches an image-only draft (blank text) through the plain path with its files", () => {
    // The server-first create path queues { text: "", files: [image] }.
    // Dispatch must hand the blank text plus the real File objects to
    // send() — send() omits the input_text block for blank text, so the
    // first message goes out as input_image blocks alone.
    const send = vi.fn().mockResolvedValue(undefined);
    const sendSlashCommand = vi.fn().mockResolvedValue(undefined);
    const file = new File(["x"], "screenshot.png", { type: "image/png" });
    dispatchInitialPrompt(
      { text: "", skill: null, files: [file] },
      "ag_abc123",
      send,
      sendSlashCommand,
    );
    expect(send).toHaveBeenCalledWith("", "ag_abc123", [file]);
    expect(sendSlashCommand).not.toHaveBeenCalled();
  });
});

describe("shouldSendInitialPrompt", () => {
  // The "ready" baseline: a carried prompt, not yet sent, on a hydrated
  // session with a resolved agent. Each test below perturbs exactly one
  // field so the assertion pins which gate it controls — if a gate is
  // dropped in the effect, the matching case flips.
  const ready = {
    initialPrompt: "read the README",
    initialPromptFileCount: 0,
    promptConversationId: "conv_abc",
    conversationId: "conv_abc",
    loadingConversation: false,
    agentId: "ag_abc123",
  } as const;

  it("sends when every gate passes", () => {
    // Proves the happy path fires. A failure here means a gate is
    // rejecting a fully-ready session — the prompt would never send.
    // Note the baseline carries NO runnerOnline field: runner liveness is
    // deliberately not a gate (the server holds the POST open while a
    // host-bound runner spins up), and the param was dropped from the
    // signature entirely — the type system, not a runtime test, is what
    // now prevents a runner gate from creeping back in.
    expect(shouldSendInitialPrompt(ready)).toBe(true);
  });

  it.each([
    ["null", null],
    ["empty string", ""],
  ] as const)("does not send when there is no carried prompt (%s)", (_label, initialPrompt) => {
    // null = user left the field blank (common case); "" = a
    // manipulated router state. Both are falsy and — with no files —
    // must never auto-send: a failure would post an empty/garbage
    // message.
    expect(shouldSendInitialPrompt({ ...ready, initialPrompt })).toBe(false);
  });

  it.each([
    ["null", null],
    ["empty string", ""],
  ] as const)("sends an image-only prompt (%s text, files attached)", (_label, initialPrompt) => {
    // The landing composer's submit gate counts attachments as content,
    // so the auto-send gate must too: an image-only first message queued
    // by the server-first create path carries blank text plus files. A
    // failure here means the session is created but the attached image
    // is silently dropped — the exact bug the composer fix exposed.
    expect(shouldSendInitialPrompt({ ...ready, initialPrompt, initialPromptFileCount: 1 })).toBe(
      true,
    );
  });

  it("waits while the conversation is still hydrating", () => {
    // Sending mid-hydration races the stream bind. A failure means the
    // streamed response could be published before the subscriber exists.
    expect(shouldSendInitialPrompt({ ...ready, loadingConversation: true })).toBe(false);
  });

  it("waits until an agent is resolved", () => {
    // chatStore.send throws on a null agentId. A failure here means the
    // send would throw before agents finished loading.
    expect(shouldSendInitialPrompt({ ...ready, agentId: null })).toBe(false);
  });

  it.each([
    ["null", null],
    ["undefined", undefined],
  ] as const)(
    "does not send on the new-chat landing (%s conversation id)",
    (_label, conversationId) => {
      // No session yet ("/" landing). The gate uses `!conversationId`, so
      // both null and undefined must reject — a change to `!== null` would
      // let undefined slip through and send into a non-existent session.
      expect(shouldSendInitialPrompt({ ...ready, conversationId })).toBe(false);
    },
  );

  it("does not send a prompt carried for one conversation into another (#flowing-message)", () => {
    // Repro for the session-switch leak: the landing composer stashes "P" for
    // conv_A and navigates to /c/A. Before the runner comes online the user
    // clicks conv_B (already running). The consume effect's setInitialPrompt
    // hasn't flushed yet, so the auto-send effect runs in the switch commit
    // with the STALE prompt (consumed for conv_A) but the NEW active session
    // (conv_B) — and send() pins the live store id, which is already conv_B.
    // Binding the prompt to its origin conversation lets the gate reject the
    // mismatch: a prompt consumed for conv_A must never post into conv_B.
    expect(
      shouldSendInitialPrompt({
        ...ready,
        promptConversationId: "conv_A",
        conversationId: "conv_B",
      }),
    ).toBe(false);
  });
});

describe("isSlashCommandText", () => {
  // The composer's command tint keys off this predicate, so it must match
  // real command drafts and reject prose / file paths.
  it.each([
    ["bare command", "/oncall"],
    ["command with args", "/cross-review fix the bug"],
    ["plugin-namespaced skill", "/dev-productivity:simplify"],
    ["leading/trailing whitespace", "  /compact  "],
  ] as const)("treats %s as a slash command", (_label, text) => {
    expect(isSlashCommandText(text)).toBe(true);
  });

  it.each([
    ["plain prose", "what does /foo do?"],
    ["absolute file path", "/etc/hosts is missing"],
    ["bare slash", "/"],
    ["empty string", ""],
  ] as const)("does not treat %s as a slash command", (_label, text) => {
    expect(isSlashCommandText(text)).toBe(false);
  });
});

describe("isUnboundCodingFork", () => {
  // The fork-source label is provenance and persists after the clone is
  // bound. Routing the directory picker on the label alone would reopen the
  // picker for a bound-but-offline fork — the bind endpoint then 400s
  // ("session already has a runner bound") and the queued prompt never
  // replays. The workspace gate (mirroring the server's needs_workspace)
  // closes that regression.
  it("is true for a fork with no workspace (never bound)", () => {
    expect(isUnboundCodingFork({ forkSourceId: "conv_src", workspace: null })).toBe(true);
  });

  it("treats undefined workspace as unbound", () => {
    expect(isUnboundCodingFork({ forkSourceId: "conv_src", workspace: undefined })).toBe(true);
  });

  it("is false once the fork is bound to a workspace", () => {
    // The regression guard: a bound fork (workspace set) that is merely
    // offline must NOT open the directory picker.
    expect(isUnboundCodingFork({ forkSourceId: "conv_src", workspace: "/Users/alice/repo" })).toBe(
      false,
    );
  });

  it("is false for a non-fork session regardless of workspace", () => {
    expect(isUnboundCodingFork({ forkSourceId: null, workspace: null })).toBe(false);
    expect(isUnboundCodingFork({ forkSourceId: null, workspace: "/Users/alice/repo" })).toBe(false);
  });

  it("treats an empty-string workspace as unbound (falsy)", () => {
    // An empty workspace string is not a real binding; the server's
    // needs_workspace is workspace IS NULL, and "" never satisfies the
    // workspace-required-for-host constraint — treat it as unbound.
    expect(isUnboundCodingFork({ forkSourceId: "conv_src", workspace: "" })).toBe(true);
  });
});

describe("unboundSessionResumableInApp", () => {
  const owner = { unbound: true, isOwner: true, importSource: null };

  it("is false unless the session is unbound", () => {
    expect(unboundSessionResumableInApp({ ...owner, unbound: false })).toBe(false);
  });

  it("is false for a non-owner (launch_runner would 404)", () => {
    // Regression: a shared viewer must not get a picker that always fails.
    expect(unboundSessionResumableInApp({ ...owner, isOwner: false })).toBe(false);
    expect(unboundSessionResumableInApp({ ...owner, isOwner: false, importSource: "claude" })).toBe(
      false,
    );
  });

  it("allows a non-import unbound session (e.g. an unbound fork)", () => {
    expect(unboundSessionResumableInApp(owner)).toBe(true);
  });

  it("allows host-portable import sources", () => {
    for (const src of ["claude", "codex", "pi", "opencode"]) {
      expect(unboundSessionResumableInApp({ ...owner, importSource: src })).toBe(true);
    }
  });

  it("blocks imports whose context does not carry to a chosen host", () => {
    // kimi has no resume path; kiro/qwen resume only from a local file on the
    // original machine — a chosen host would launch with no context.
    for (const src of ["kimi", "kiro", "qwen"]) {
      expect(unboundSessionResumableInApp({ ...owner, importSource: src })).toBe(false);
    }
  });
});

describe("opensResumePicker", () => {
  it("opens for an unbound fork or a resumable host-less session", () => {
    const idle = { unboundFork: false, resumableUnbound: false, sandboxLaunching: false };
    expect(opensResumePicker({ ...idle, unboundFork: true })).toBe(true);
    expect(opensResumePicker({ ...idle, resumableUnbound: true })).toBe(true);
    expect(opensResumePicker(idle)).toBe(false);
  });

  it("stays closed while a managed-sandbox launch places the session", () => {
    // A sandbox clone remains unbound until its sandbox registers; the server
    // places it and holds the first send for the launch.
    expect(
      opensResumePicker({ unboundFork: true, resumableUnbound: true, sandboxLaunching: true }),
    ).toBe(false);
    expect(
      opensResumePicker({ unboundFork: false, resumableUnbound: true, sandboxLaunching: true }),
    ).toBe(false);
  });
});

// The routing gates the ChatPage call site uses. The deployment flag is half of
// each gate: a session-shape-eligible session on a server WITHOUT a routing
// client must show no routing control at all, and neither must one while the
// `/v1/info` probe is still in flight.
describe("routing eligibility gates", () => {
  function info(smartRouting: boolean, sources?: { external: boolean; oss: boolean }): ServerInfo {
    return {
      accounts_enabled: false,
      single_user: false,
      login_url: null,
      needs_setup: false,
      databricks_features: false,
      managed_sandboxes_enabled: false,
      sandbox_provider: null,
      enabled_connections: [],
      sharing_mode: "on",
      public_sharing_enabled: true,
      server_version: null,
      smart_routing_enabled: smartRouting,
      smart_routing_sources: sources ?? { external: smartRouting, oss: smartRouting },
      features: {},
      harness_install_enabled: false,
      installable_harnesses: [],
      dictation_available: false,
    };
  }

  // Top-level agent sessions: an SDK one for the per-turn gate, a native
  // Claude Code one for the sub-agent gate (its own model is baked at launch).
  const sdkSession = {
    agentName: "coder",
    parentSessionId: null,
    harness: "claude-sdk",
  } as unknown as Session;
  const nativeSession = {
    agentName: "coder",
    parentSessionId: null,
    harness: "claude-native",
    labels: { "omnigent.wrapper": "claude-code" },
    // Routed: a native session's spawn-routing apparatus is installed at
    // launch, so only a Smart Routing one carries the switch.
    costControlModeOverride: "on",
  } as unknown as Session;

  it.each([true, false] as const)("cost routing follows the server flag (%s)", (flag) => {
    expect(isCostRoutingEligible(info(flag), sdkSession)).toBe(flag);
  });

  it.each([true, false] as const)("subagent routing follows the server flag (%s)", (flag) => {
    expect(isSubagentRoutingEligible(info(flag), nativeSession)).toBe(flag);
  });

  it("both gates are off while the info probe is loading", () => {
    expect(isCostRoutingEligible("loading", sdkSession)).toBe(false);
    expect(isSubagentRoutingEligible("loading", nativeSession)).toBe(false);
  });

  it("a native pane follows the per-family router sources for cost routing", () => {
    // The judge answers for any family, gateway-backed or not.
    expect(isCostRoutingEligible(info(true, { external: false, oss: true }), nativeSession)).toBe(
      true,
    );
    // External-only: the family must be gateway-backed on the session's host.
    const externalOnly = info(true, { external: true, oss: false });
    expect(
      isCostRoutingEligible(externalOnly, nativeSession, {
        gateway_inference: { "claude-native": false },
      }),
    ).toBe(false);
    expect(
      isCostRoutingEligible(externalOnly, nativeSession, {
        gateway_inference: { "claude-native": true },
      }),
    ).toBe(true);
    // An absent host row reads as backed (older host / no row), like the
    // landing's gate.
    expect(isCostRoutingEligible(externalOnly, nativeSession)).toBe(true);
    // No router at all: the option is withheld.
    expect(isCostRoutingEligible(info(true, { external: false, oss: false }), nativeSession)).toBe(
      false,
    );
    expect(isSubagentRoutingEligible(info(true), nativeSession)).toBe(true);
  });

  it("evaluates an optimistic (temp) seeded session by the same rules, harness-only", () => {
    // The in-session temp composer builds this shape from the create seed:
    // a bound-agent name + the create harness, with NO wrapper labels. Native
    // detection falls back to the harness, so it is eligible under the judge.
    const seededNative = {
      agentName: "coder",
      parentSessionId: null,
      harness: "claude-native",
    } as unknown as Session;
    expect(isCostRoutingEligible(info(true, { external: false, oss: true }), seededNative)).toBe(
      true,
    );
    // A seed with no bound agent is NOT eligible — the guard is never bypassed
    // just because the conversation is a fresh temp id.
    const seededNoAgent = { ...seededNative, agentName: null } as unknown as Session;
    expect(isCostRoutingEligible(info(true), seededNoAgent)).toBe(false);
  });

  it("derives the temp-session native model-picker kind from the seeded native harness (#7039 P1)", () => {
    // The temp capabilitySource has no server session and no sidebar wrapper
    // identity, so it derives the wrapper label from the SEEDED native harness
    // (the create identity). Without this the native model/effort/permission
    // controls fail closed on the optimistic route. Mirrors the ChatPage
    // derivation: nativeCodingAgentForHarness(seededHarness).wrapperLabel →
    // modelPickerKindForConv.
    for (const [harness, kind] of [
      ["codex-native", "codex"],
      ["claude-native", "claude"],
    ] as const) {
      const native = nativeCodingAgentForHarness(harness);
      expect(native).toBeDefined();
      const capabilitySource = {
        labels: { [WRAPPER_LABEL_KEY]: native!.wrapperLabel },
        harness,
      };
      expect(modelPickerKindForConv(capabilitySource)).toBe(kind);
    }
    // A bundle/SDK harness has no native picker — controls correctly stay hidden
    // (the seed's pickedHarness fallback for a non-native agent).
    expect(modelPickerKindForConv({ labels: {}, harness: "claude-sdk" })).toBeNull();
  });

  it("a non-native SDK session is subagent-routing eligible whatever its harness", () => {
    // Its spawns go through the session-create path, not the native hook, so the
    // harness allowlist doesn't apply.
    const piSession = { ...sdkSession, harness: "pi" } as unknown as Session;
    expect(isSubagentRoutingEligible(info(true), piSession)).toBe(true);
  });

  it("a pinned codex Smart Routing session offers the subagent-routing switch", () => {
    // Its launch installs the generated hooks.json spawn gate and the
    // routed-spawn pre-approvals, same as the claude arm; what it does not get
    // is cross-family picks, which is not a knob.
    const codex = {
      ...nativeSession,
      harness: "codex-native",
      labels: { "omnigent.wrapper": "codex-cli" },
    } as unknown as Session;
    expect(isSubagentRoutingEligible(info(true), codex)).toBe(true);
    const autoCodex = {
      ...codex,
      labels: { ...codex.labels, "omnigent.routing.auto_harness": "1" },
    } as unknown as Session;
    expect(isSubagentRoutingEligible(info(true), autoCodex)).toBe(true);
    // Plain codex is the one class that never reads the switch.
    const plainCodex = { ...codex, costControlModeOverride: null } as unknown as Session;
    expect(isSubagentRoutingEligible(info(true), plainCodex)).toBe(false);
  });

  it("a plain native session has no subagent-routing switch to offer", () => {
    const plain = { ...nativeSession, costControlModeOverride: null } as unknown as Session;
    expect(isSubagentRoutingEligible(info(true), plain)).toBe(false);
  });

  it("both gates are off for a sub-agent (child) session even with the flag on", () => {
    const child = { ...sdkSession, parentSessionId: "conv_parent" } as unknown as Session;
    expect(isCostRoutingEligible(info(true), child)).toBe(false);
    expect(isSubagentRoutingEligible(info(true), child)).toBe(false);
  });
});

describe("useInitialPromptDispatch", () => {
  const prompt: PendingInitialPrompt = { text: "Fix the build", skill: null };
  interface Props {
    conversationId: string | null;
    loadingConversation: boolean;
    agentId: string | null;
  }
  const loaded = (conversationId: string | null): Props => ({
    conversationId,
    loadingConversation: false,
    agentId: "agent_1",
  });
  const loading = (conversationId: string): Props => ({
    conversationId,
    loadingConversation: true,
    agentId: "agent_1",
  });
  function renderDispatch(initial: Props, options: { reactStrictMode?: boolean } = {}) {
    const dispatch = vi.fn();
    const rendered = renderHook(
      (props: Props) => useInitialPromptDispatch({ ...props, dispatch }),
      {
        initialProps: initial,
        ...options,
      },
    );
    return { dispatch, ...rendered };
  }

  it("sends a prompt accepted while the session loads, once, after the page navigates away and back", () => {
    const { dispatch, rerender } = renderDispatch(loading("conv_away_1"));
    act(() => setPendingInitialPrompt("conv_away_1", prompt));
    expect(dispatch).not.toHaveBeenCalled();
    // Navigating away returns the prompt to the store instead of dropping it.
    rerender(loaded("conv_elsewhere_1"));
    expect(dispatch).not.toHaveBeenCalled();
    rerender(loaded("conv_away_1"));
    expect(dispatch).toHaveBeenCalledTimes(1);
    expect(dispatch).toHaveBeenCalledWith(prompt, "agent_1");
    // Re-renders and another visit don't send it again.
    rerender(loaded("conv_away_1"));
    rerender(loaded("conv_elsewhere_1"));
    rerender(loaded("conv_away_1"));
    expect(dispatch).toHaveBeenCalledTimes(1);
  });

  it("returns an unsent prompt when the page unmounts, and a later mount sends it once", () => {
    const first = renderDispatch(loading("conv_unmount_1"));
    act(() => setPendingInitialPrompt("conv_unmount_1", prompt));
    first.unmount();
    expect(first.dispatch).not.toHaveBeenCalled();
    const second = renderDispatch(loaded("conv_unmount_1"));
    expect(second.dispatch).toHaveBeenCalledTimes(1);
    expect(second.dispatch).toHaveBeenCalledWith(prompt, "agent_1");
  });

  it("sends a stashed prompt once under StrictMode's double-invoked effects", () => {
    setPendingInitialPrompt("conv_strict_1", prompt);
    const { dispatch } = renderDispatch(loaded("conv_strict_1"), { reactStrictMode: true });
    expect(dispatch).toHaveBeenCalledTimes(1);
    expect(dispatch).toHaveBeenCalledWith(prompt, "agent_1");
  });

  it("sends an accepted prompt once under StrictMode's double-invoked effects", () => {
    const { dispatch } = renderDispatch(loaded("conv_strict_2"), { reactStrictMode: true });
    act(() => setPendingInitialPrompt("conv_strict_2", prompt));
    expect(dispatch).toHaveBeenCalledTimes(1);
  });

  it("listens for its conversation's prompts only while mounted", () => {
    const { dispatch, unmount } = renderDispatch(loaded("conv_listen_1"));
    unmount();
    setPendingInitialPrompt("conv_listen_1", prompt);
    expect(dispatch).not.toHaveBeenCalled();
    expect(consumePendingInitialPrompt("conv_listen_1")).toEqual(prompt);
  });
});

describe("useInitialPromptDispatch queueing", () => {
  const first: PendingInitialPrompt = { text: "first", skill: null };
  const second: PendingInitialPrompt = { text: "second", skill: null };
  const loaded = (conversationId: string) => ({
    conversationId,
    loadingConversation: false,
    agentId: "agent_1",
  });

  it("sends a prompt stashed after an earlier one was sent", () => {
    const dispatch = vi.fn();
    renderHook((props) => useInitialPromptDispatch({ ...props, dispatch }), {
      initialProps: loaded("conv_queue_after"),
    });
    act(() => setPendingInitialPrompt("conv_queue_after", first));
    act(() => setPendingInitialPrompt("conv_queue_after", second));
    expect(dispatch.mock.calls.map(([prompt]) => prompt)).toEqual([first, second]);
  });

  it("sends a prompt stashed while another is held, after it", () => {
    const dispatch = vi.fn();
    const { rerender } = renderHook((props) => useInitialPromptDispatch({ ...props, dispatch }), {
      initialProps: {
        conversationId: "conv_queue_held",
        loadingConversation: true,
        agentId: "agent_1",
      },
    });
    act(() => setPendingInitialPrompt("conv_queue_held", first));
    act(() => setPendingInitialPrompt("conv_queue_held", second));
    expect(dispatch).not.toHaveBeenCalled();
    rerender(loaded("conv_queue_held"));
    expect(dispatch.mock.calls.map(([prompt]) => prompt)).toEqual([first, second]);
  });

  it("returns both held and waiting prompts in order when the page unmounts", () => {
    const held = renderHook((props) => useInitialPromptDispatch({ ...props, dispatch: vi.fn() }), {
      initialProps: {
        conversationId: "conv_queue_unmount",
        loadingConversation: true,
        agentId: "agent_1",
      },
    });
    act(() => setPendingInitialPrompt("conv_queue_unmount", first));
    act(() => setPendingInitialPrompt("conv_queue_unmount", second));
    held.unmount();
    const dispatch = vi.fn();
    renderHook((props) => useInitialPromptDispatch({ ...props, dispatch }), {
      initialProps: loaded("conv_queue_unmount"),
    });
    expect(dispatch.mock.calls.map(([prompt]) => prompt)).toEqual([first, second]);
  });
});

describe("initialPromptAgentId", () => {
  it("uses the session's bound agent on a session route, not the selected one from another chat", () => {
    expect(
      initialPromptAgentId({
        urlConvId: "conv_1",
        boundAgentId: "agent_bound",
        agentId: "agent_selected",
      }),
    ).toBe("agent_bound");
  });

  it("uses the selected agent on the landing page", () => {
    expect(
      initialPromptAgentId({
        urlConvId: null,
        boundAgentId: "agent_bound",
        agentId: "agent_selected",
      }),
    ).toBe("agent_selected");
  });

  it("falls back to the selected agent when a session has no bound agent yet", () => {
    expect(
      initialPromptAgentId({ urlConvId: "conv_1", boundAgentId: null, agentId: "agent_selected" }),
    ).toBe("agent_selected");
  });
});
