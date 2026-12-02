import { describe, expect, it } from "vitest";
import type { ProjectTicket } from "@/lib/projectTicketsApi";
import {
  boardCardFilter,
  matchesCardFilter,
  ticketNeedsInput,
  withBoardCardFilter,
} from "./boardCardFilter";

function card(overrides: Partial<ProjectTicket>): ProjectTicket {
  return { id: "t1", labels: [], ...overrides } as ProjectTicket;
}

const ASK = {
  reason: "owner",
  responders: ["ann@example.com"],
  raised_by_user_id: null,
  raised_by_session_id: "s1",
  raised_at: 100,
  ask_position: 3,
  question: "Which one?",
} as unknown as ProjectTicket["waiting_on"];

describe("boardCardFilter", () => {
  it("reads the view from the address, including links saved before the rename", () => {
    expect(boardCardFilter(new URLSearchParams("needs=input"))).toBe("needs-input");
    expect(boardCardFilter(new URLSearchParams("needs=you"))).toBe("needs-input");
    expect(boardCardFilter(new URLSearchParams("stalled=1"))).toBe("stalled");
    expect(boardCardFilter(new URLSearchParams("ticket=t1"))).toBeNull();
  });

  it("switches views and keeps the rest of the address", () => {
    const search = new URLSearchParams("ticket=t1&needs=you");
    expect(withBoardCardFilter(search, "stalled").toString()).toBe("ticket=t1&stalled=1");
    expect(withBoardCardFilter(search, "needs-input").toString()).toBe("ticket=t1&needs=input");
    expect(withBoardCardFilter(search, null).toString()).toBe("ticket=t1");
  });
});

describe("ticketNeedsInput", () => {
  it("counts an open ask for anyone, and not an answered one", () => {
    expect(ticketNeedsInput(card({ waiting_on: ASK }))).toBe(true);
    // The label can outlive the answer; the server's null wins.
    expect(
      ticketNeedsInput(card({ waiting_on: null, labels: [{ key: "needs-human", value: "x" }] })),
    ).toBe(false);
  });

  it("falls back to the label on servers that don't say whom a card waits on", () => {
    expect(ticketNeedsInput(card({ labels: [{ key: "needs-human", value: "x" }] }))).toBe(true);
    expect(ticketNeedsInput(card({ labels: [{ key: "kind", value: "ux" }] }))).toBe(false);
  });

  it("is the Needs input view's test, and stalled is the other", () => {
    const stalled = card({ stall: { idle_since: 0, after_s: 10 } });
    expect(matchesCardFilter(card({ waiting_on: ASK }), "needs-input", 50_000)).toBe(true);
    expect(matchesCardFilter(stalled, "needs-input", 50_000)).toBe(false);
    expect(matchesCardFilter(stalled, "stalled", 50_000)).toBe(true);
  });
});
