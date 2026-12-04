import { describe, expect, it } from "vitest";
import type { ProjectTicket } from "@/lib/projectTicketsApi";
import {
  boardCardFilter,
  matchesCardFilter,
  ticketNeedsInput,
  ticketNeedsViewer,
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
  it("reads the view from the address", () => {
    expect(boardCardFilter(new URLSearchParams("needs=input"))).toBe("needs-input");
    expect(boardCardFilter(new URLSearchParams("needs=you"))).toBe("needs-you");
    expect(boardCardFilter(new URLSearchParams("stalled=1"))).toBe("stalled");
    expect(boardCardFilter(new URLSearchParams("ticket=t1"))).toBeNull();
  });

  it("switches views and keeps the rest of the address", () => {
    const search = new URLSearchParams("ticket=t1&needs=you");
    expect(withBoardCardFilter(search, "stalled").toString()).toBe("ticket=t1&stalled=1");
    expect(withBoardCardFilter(search, "needs-input").toString()).toBe("ticket=t1&needs=input");
    expect(withBoardCardFilter(search, "needs-you").toString()).toBe("ticket=t1&needs=you");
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
    expect(matchesCardFilter(card({ waiting_on: ASK }), "needs-input", 50_000, null)).toBe(true);
    expect(matchesCardFilter(stalled, "needs-input", 50_000, null)).toBe(false);
    expect(matchesCardFilter(stalled, "stalled", 50_000, null)).toBe(true);
  });
});

describe("ticketNeedsViewer", () => {
  const approvers = {
    ...ASK,
    reason: "product-ok",
    responders: ["ann@example.com", "owen@example.com"],
    raised_by_user_id: "dan@example.com",
  } as ProjectTicket["waiting_on"];

  it("matches an ask for you by name, or through a group you're in", () => {
    expect(ticketNeedsViewer(card({ waiting_on: ASK }), "ann@example.com")).toBe(true);
    // A product-ok ask waits on every product approver.
    expect(ticketNeedsViewer(card({ waiting_on: approvers }), "owen@example.com")).toBe(true);
    expect(
      matchesCardFilter(card({ waiting_on: approvers }), "needs-you", 0, "ann@example.com"),
    ).toBe(true);
  });

  it("leaves out asks for other people, your own asks and answered ones", () => {
    expect(ticketNeedsViewer(card({ waiting_on: ASK }), "sam@example.com")).toBe(false);
    expect(ticketNeedsViewer(card({ waiting_on: approvers }), "dan@example.com")).toBe(false);
    expect(ticketNeedsViewer(card({ waiting_on: null }), "ann@example.com")).toBe(false);
    expect(ticketNeedsViewer(card({ waiting_on: ASK }), null)).toBe(false);
    // An older server says only that someone is needed, not who.
    expect(
      ticketNeedsViewer(card({ labels: [{ key: "needs-human", value: "x" }] }), "ann@example.com"),
    ).toBe(false);
  });
});
