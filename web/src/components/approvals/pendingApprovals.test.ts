import { describe, expect, it } from "vitest";
import { verdictForSettledPrompt } from "./pendingApprovals";

describe("verdictForSettledPrompt", () => {
  it("shows the recorded action when a different verdict settled the prompt", () => {
    expect(
      verdictForSettledPrompt({ state: "answered", action: "decline", matches: false }, "a1"),
    ).toEqual({ action: "decline", attempt: "a1" });
  });

  it("never shows a submitted answer for a closed prompt: an expired one reads as expired", () => {
    expect(verdictForSettledPrompt({ state: "closed", action: null, matches: false })).toEqual({
      action: "auto_resolved",
      reason: "unanswered",
      attempt: undefined,
    });
  });

  it("shows a cancellation as cancelled", () => {
    expect(verdictForSettledPrompt({ state: "closed", action: "cancel", matches: false })).toEqual({
      action: "cancel",
      attempt: undefined,
    });
  });

  it("shows a confirmed native outcome neutrally, not as the attempted answer", () => {
    expect(verdictForSettledPrompt({ state: "confirmed", action: null, matches: false })).toEqual({
      action: "auto_resolved",
      attempt: undefined,
    });
  });
});
