// The active-turn mapping that drives the TurnRail highlight. The transcript
// feeds it the bubble index at the viewport midpoint (from the virtualizer's
// getVirtualItemForOffset, a lookup over ALL items — mounted or not), and this
// resolves the owning user turn. Pure, so it's tested without the virtualizer,
// which is what makes it robust to windowing: it never touches the DOM.

import { describe, expect, it } from "vitest";
import type { Bubble } from "@/lib/renderItems";
import { activeTurnIdAtBubbleIndex, buildTranscriptTurns } from "./Transcript";

function user(itemId: string): Extract<Bubble, { kind: "user" }> {
  return { kind: "user", itemId, content: [{ type: "input_text", text: `msg ${itemId}` }] };
}

function systemUser(itemId: string): Extract<Bubble, { kind: "user" }> {
  return { kind: "user", itemId, content: [{ type: "input_text", text: "[System: interrupted]" }] };
}

function assistant(stableId: string, text = "reply"): Extract<Bubble, { kind: "assistant" }> {
  return {
    kind: "assistant",
    responseId: `resp_${stableId}`,
    stableId,
    lifecycle: "completed",
    error: null,
    items: [{ kind: "text", itemId: stableId, text, final: true }],
  };
}

describe("buildTranscriptTurns", () => {
  it("reuses equal turn records and the array across fresh bubble objects", () => {
    const previous = buildTranscriptTurns([user("u0"), assistant("a0"), user("u1")]);
    const next = buildTranscriptTurns([user("u0"), assistant("a0"), user("u1")], previous);

    expect(next).toBe(previous);
    expect(next).toEqual([
      { itemId: "u0", userText: "msg u0", responsePreview: "reply" },
      { itemId: "u1", userText: "msg u1", responsePreview: "" },
    ]);
    expect(buildTranscriptTurns([], [])).toEqual([]);
  });

  it("updates the streaming preview until its leading 240 characters stop changing", () => {
    const prefix = [user("u0"), assistant("a0"), user("u1")];
    const empty = buildTranscriptTurns([...prefix, assistant("a1", "  ")]);
    const short = buildTranscriptTurns([...prefix, assistant("a1", " hello ")], empty);
    expect(short).not.toBe(empty);
    expect(short[0]).toBe(empty[0]);
    expect(short[1]?.responsePreview).toBe("hello");

    const preview = "a".repeat(240);
    const full = buildTranscriptTurns([...prefix, assistant("a1", preview)], short);
    expect(full).not.toBe(short);
    expect(full[1]?.responsePreview).toBe(preview);
    expect(buildTranscriptTurns([...prefix, assistant("a1", `${preview} tail`)], full)).toBe(full);
    expect(buildTranscriptTurns([...prefix, assistant("a1", `b${preview}`)], full)).not.toBe(full);
  });

  it("does not reread unchanged prompts or markers as a reply streams", () => {
    let reads = 0;
    const trackedText = (value: string) => ({
      type: "input_text" as const,
      get text() {
        reads++;
        return value;
      },
    });
    const prompt = { ...user("u0"), content: [trackedText("Review [Attached: src/app.ts]")] };
    const marker = { ...user("m0"), content: [trackedText("[System: session resumed]")] };
    const previous = buildTranscriptTurns([prompt, marker, assistant("a0", "start")]);

    reads = 0;
    const next = buildTranscriptTurns(
      [{ ...prompt }, { ...marker }, assistant("a0", "started")],
      previous,
    );
    expect(reads).toBe(0);
    expect(next).toEqual([
      { itemId: "u0", userText: "Review @src/app.ts", responsePreview: "started" },
    ]);
    expect(buildTranscriptTurns([systemUser("u0"), user("m0")], next)).toEqual([
      { itemId: "m0", userText: "msg m0", responsePreview: "" },
    ]);
  });

  it("keeps the first nonblank assistant text as the preview and stops at the next turn", () => {
    const bubbles = [
      user("u0"),
      systemUser("system"),
      assistant("blank", " \n "),
      assistant("first", "  first reply  "),
      assistant("later", "later reply"),
      user("u1"),
      user("u2"),
      assistant("last", "last reply"),
    ];
    const previous = buildTranscriptTurns(bubbles);
    expect(previous.map((turn) => turn.responsePreview)).toEqual(["first reply", "", "last reply"]);
    expect(
      buildTranscriptTurns(
        bubbles.map((bubble) =>
          bubble.kind === "assistant" && bubble.stableId === "later"
            ? assistant("later", "changed later reply")
            : bubble,
        ),
        previous,
      ),
    ).toBe(previous);
  });

  it.each([
    {
      ...user("u0"),
      content: [{ type: "input_text" as const, text: "edited prompt" }],
      userText: "edited prompt",
    },
    // Keeps u0's original prompt text: only the itemId changes, so this case
    // fails if the reuse check drops its itemId comparison.
    { ...user("u0"), itemId: "renamed", userText: "msg u0" },
  ])("replaces turns when a user record changes: $itemId", (changedUser) => {
    const previous = buildTranscriptTurns([user("u0"), assistant("a0"), user("u1")]);
    const next = buildTranscriptTurns([changedUser, assistant("a0"), user("u1")], previous);

    expect(next).not.toBe(previous);
    expect(next[0]).not.toBe(previous[0]);
    expect(next[0]?.userText).toBe(changedUser.userText);
    expect(next[0]?.itemId).toBe(changedUser.itemId);
    expect(next[1]).toBe(previous[1]);
  });

  it("replaces the array for prepends, appends, removals, and turn reorders", () => {
    const previous = buildTranscriptTurns([user("u0"), user("u1")]);
    for (const ids of [["older", "u0", "u1"], ["u0", "u1", "newer"], ["u0"], [], ["u1", "u0"]]) {
      const next = buildTranscriptTurns(ids.map(user), previous);
      expect(next).not.toBe(previous);
      expect(next.map((turn) => turn.itemId)).toEqual(ids);
    }
  });

  it("updates the turns when messages from other sessions are hidden", () => {
    const peer = {
      ...user("peer"),
      content: [{ type: "input_text" as const, text: "[Message from session s_src]\nreport" }],
    };
    const bubbles = [user("u0"), peer, assistant("a0"), user("u1")];
    const shown = buildTranscriptTurns(bubbles);
    const hidden = buildTranscriptTurns(bubbles, shown, true);

    expect(shown.map((turn) => turn.itemId)).toEqual(["u0", "peer", "u1"]);
    expect(hidden.map((turn) => turn.itemId)).toEqual(["u0", "u1"]);
    expect(buildTranscriptTurns(bubbles, hidden, true)).toBe(hidden);
    expect(buildTranscriptTurns(bubbles, hidden)).toEqual(shown);
  });
});

describe("activeTurnIdAtBubbleIndex", () => {
  // [u0, a, a, u1, a, a] — a long reply spans several bubbles per turn.
  const bubbles: Bubble[] = [
    user("u0"),
    assistant("a0a"),
    assistant("a0b"),
    user("u1"),
    assistant("a1a"),
    assistant("a1b"),
  ];

  it("resolves the user turn owning the midpoint index", () => {
    // Midpoint lands on turn 0's reply (index 2) → turn u0 owns it, even though
    // its user bubble (index 0) is several rows above and would be windowed out.
    expect(activeTurnIdAtBubbleIndex(bubbles, 2)).toBe("u0");
    // Midpoint on turn 1's reply (index 5) → u1.
    expect(activeTurnIdAtBubbleIndex(bubbles, 5)).toBe("u1");
  });

  it("returns the turn's own user bubble when the midpoint is on it", () => {
    expect(activeTurnIdAtBubbleIndex(bubbles, 3)).toBe("u1");
  });

  it("clamps an out-of-range index to the last turn / into range", () => {
    // Past the end (windowed-out below) clamps to the last bubble → last turn.
    expect(activeTurnIdAtBubbleIndex(bubbles, 999)).toBe("u1");
    // Negative clamps to 0 → first turn.
    expect(activeTurnIdAtBubbleIndex(bubbles, -5)).toBe("u0");
  });

  it("falls back to the first user turn when the index precedes every one", () => {
    // Leading assistant bubbles (no user turn yet) then a user turn.
    const leadingReply: Bubble[] = [assistant("x"), assistant("y"), user("u0")];
    expect(activeTurnIdAtBubbleIndex(leadingReply, 0)).toBe("u0");
  });

  it("skips system-marker user bubbles", () => {
    // [u0, sys, a] — the [System: …] marker is not a navigable turn.
    const withSystem: Bubble[] = [user("u0"), systemUser("sys"), assistant("a")];
    expect(activeTurnIdAtBubbleIndex(withSystem, 1)).toBe("u0");
    expect(activeTurnIdAtBubbleIndex(withSystem, 2)).toBe("u0");
  });

  it("returns null for an empty transcript", () => {
    expect(activeTurnIdAtBubbleIndex([], 0)).toBeNull();
  });

  it("returns null when no user turn exists (tool/assistant-only)", () => {
    expect(activeTurnIdAtBubbleIndex([assistant("a"), assistant("b")], 1)).toBeNull();
  });
});
