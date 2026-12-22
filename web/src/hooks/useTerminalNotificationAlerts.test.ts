import { renderHook } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import type { Suggestion } from "@/lib/proactiveInbox";
import {
  isUnreadTerminalNotification,
  terminalNotificationText,
  useTerminalNotificationAlerts,
} from "./useTerminalNotificationAlerts";

const inbox = vi.hoisted(() => ({
  value: { enabled: true, isLoading: false, items: [] as Suggestion[] },
}));
const showNotification = vi.hoisted(() => vi.fn());
const navigate = vi.hoisted(() => vi.fn());

vi.mock("@/hooks/useProactiveInbox", () => ({ useProactiveInbox: () => inbox.value }));
vi.mock("@/hooks/useViewerId", () => ({ useIdentityReady: () => true }));
vi.mock("@/lib/browserNotifications", () => ({ showNotification }));
vi.mock("@/lib/routing", () => ({ useNavigate: () => navigate }));

function card(id: string, overrides: Partial<Suggestion> = {}): Suggestion {
  return {
    id,
    kind: "info",
    title: "Round",
    bodyMd: "Pick a variant\\!",
    links: [{ type: "terminal", ref: "sess", terminal: "bash", terminal_session: "s1" }],
    actions: [],
    media: [],
    sourceSessionId: "sess",
    agentId: "agent",
    status: "unread",
    resolution: "none",
    createdAt: 1,
    ...overrides,
  };
}

describe("useTerminalNotificationAlerts", () => {
  beforeEach(() => {
    showNotification.mockClear();
    inbox.value = { enabled: true, isLoading: false, items: [] };
  });

  it("notifies once per new unread terminal card, not for cards already there", () => {
    inbox.value = { ...inbox.value, items: [card("old")] };
    const { rerender } = renderHook(() => useTerminalNotificationAlerts());
    expect(showNotification).not.toHaveBeenCalled();

    inbox.value = { ...inbox.value, items: [card("new"), card("old")] };
    rerender();
    inbox.value = { ...inbox.value, items: [card("new"), card("old")] };
    rerender();

    expect(showNotification).toHaveBeenCalledTimes(1);
    const shown = showNotification.mock.calls[0][0];
    expect(shown).toMatchObject({
      title: "Round",
      body: "Pick a variant!",
      navigatePath: "/c/sess?terminal=bash&terminal_session=s1",
    });
    shown.onClick();
    expect(navigate).toHaveBeenCalledWith("/c/sess?terminal=bash&terminal_session=s1");
  });

  it("waits for the first load before deciding what is new", () => {
    inbox.value = { ...inbox.value, isLoading: true };
    const { rerender } = renderHook(() => useTerminalNotificationAlerts());
    inbox.value = { enabled: true, isLoading: false, items: [card("there-before")] };
    rerender();

    expect(showNotification).not.toHaveBeenCalled();
  });
});

describe("terminal notification helpers", () => {
  it("shows the program's text without the server's Markdown escapes", () => {
    expect(terminalNotificationText("Pick \\*one\\* \\[variant\\]")).toBe("Pick *one* [variant]");
  });

  it("matches only unread cards whose first link is a terminal", () => {
    expect(isUnreadTerminalNotification(card("a"))).toBe(true);
    expect(isUnreadTerminalNotification(card("b", { status: "read" }))).toBe(false);
    expect(
      isUnreadTerminalNotification(card("c", { links: [{ type: "session", ref: "sess" }] })),
    ).toBe(false);
  });
});
