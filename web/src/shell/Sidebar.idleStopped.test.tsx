// The sidebar's idle-stopped treatment: a session whose agent stopped after the
// idle timeout dims like a muted session and names the reason to screen
// readers, while a live idle session, a working session, and a session still
// inside its startup grace read normally. The liveness updates ride the same
// row object, so these tests also pin the row memo comparator.
import { act, cleanup, screen, within } from "@testing-library/react";

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("@/hooks/useScopeCache", () => import("@/test/mockScopeCache"));

vi.mock("@/hooks/useConversations", async () => {
  const { conversationHooksMock } = await import("@/test/sidebarMockHelpers");
  return conversationHooksMock();
});

vi.mock("@/components/PermissionsModal", () => ({ PermissionsModal: () => null }));

import { type Conversation, useConversations } from "@/hooks/useConversations";
import {
  markConversationUnread,
  resetReadStateForTests,
  seedReadState,
} from "@/hooks/useUnseenConversations";
import { markRunnerOnline, resetRunnerEverOnlineForTests } from "@/hooks/sessionIdleStopped";
import { FALLBACK_SERVER_INFO } from "@/lib/capabilities";
import { renderSidebar } from "@/test/sidebarTestHelpers";
import { conversationPage } from "@/test/sidebarMockHelpers";

const useConvMock = vi.mocked(useConversations);

function conv(id: string, title: string, partial: Partial<Conversation> = {}): Conversation {
  return {
    id,
    object: "conversation",
    title,
    created_at: 1_700_000_000,
    updated_at: 1_700_000_000,
    labels: {},
    // Owner absent → the viewer owns it; idle → no other state claims the row.
    permission_level: null,
    status: "idle",
    ...partial,
  };
}

function mockConversations(conversations: Conversation[]) {
  useConvMock.mockImplementation(() => conversationPage(conversations));
}

function rowFor(title: string): HTMLElement {
  return screen.getByRole("link", { name: new RegExp(title) }).closest("li") as HTMLElement;
}

function titleSpan(row: HTMLElement, title: string): HTMLElement | null {
  const link = within(row).getByRole("link", { name: new RegExp(title) });
  return link.querySelector("span.relative");
}

function isDimmed(row: HTMLElement, title: string): boolean {
  return titleSpan(row, title)?.classList.contains("text-muted-foreground") ?? false;
}

function idleStoppedText(row: HTMLElement): Element | null {
  const link = within(row).getByRole("link", { name: new RegExp("Asleep session") });
  return (
    [...link.querySelectorAll("span.sr-only")].find((el) =>
      el.textContent?.includes("Agent stopped after being idle"),
    ) ?? null
  );
}

beforeEach(() => {
  resetRunnerEverOnlineForTests();
  resetReadStateForTests();
  mockConversations([
    conv("conv_asleep", "Asleep session", { runner_online: true, host_online: true }),
  ]);
  seedReadState([{ id: "conv_asleep", updated_at: 1_700_000_000 }]);
});

afterEach(() => {
  cleanup();
  resetRunnerEverOnlineForTests();
});

describe("sidebar idle-stopped row", () => {
  it("dims with the muted style on same-row liveness updates, live → runner down → host down", () => {
    const { setOpen } = renderSidebar();

    // Live idle: a live runner never dims.
    const row = rowFor("Asleep session");
    expect(isDimmed(row, "Asleep session")).toBe(false);
    expect(idleStoppedText(row)).toBeNull();

    // The runner's idle shutdown changes only the row's liveness fields.
    mockConversations([
      conv("conv_asleep", "Asleep session", { runner_online: false, host_online: true }),
    ]);
    act(() => setOpen(false));
    act(() => setOpen(true));

    expect(isDimmed(row, "Asleep session")).toBe(true);
    expect(idleStoppedText(row)).toHaveTextContent("Agent stopped after being idle");

    // A host-offline update must clear the treatment the same way.
    mockConversations([
      conv("conv_asleep", "Asleep session", { runner_online: false, host_online: false }),
    ]);
    act(() => setOpen(false));
    act(() => setOpen(true));

    expect(isDimmed(row, "Asleep session")).toBe(false);
    expect(idleStoppedText(row)).toBeNull();
  });

  it("dims once the startup grace lapses with no data change", () => {
    vi.useFakeTimers();
    try {
      const createdAt = 1_800_000_000;
      vi.setSystemTime((createdAt + 10) * 1000);
      mockConversations([
        conv("conv_asleep", "Asleep session", {
          runner_online: false,
          host_online: true,
          created_at: createdAt,
        }),
      ]);
      renderSidebar();

      const row = rowFor("Asleep session");
      expect(isDimmed(row, "Asleep session")).toBe(false);
      expect(idleStoppedText(row)).toBeNull();

      // Only the clock moves past the 45 s startup grace.
      act(() => vi.advanceTimersByTime(36_000));

      expect(isDimmed(row, "Asleep session")).toBe(true);
      expect(idleStoppedText(row)).toHaveTextContent("Agent stopped after being idle");
    } finally {
      vi.useRealTimers();
    }
  });

  it("dims inside the grace once the runner was seen online and dropped", () => {
    markRunnerOnline("conv_asleep");
    const createdAt = Math.floor(Date.now() / 1000) - 10;
    mockConversations([
      conv("conv_asleep", "Asleep session", {
        runner_online: false,
        host_online: true,
        created_at: createdAt,
      }),
    ]);
    renderSidebar();

    expect(isDimmed(rowFor("Asleep session"), "Asleep session")).toBe(true);
  });

  it("keeps a working session's own state instead of dimming it", () => {
    mockConversations([
      conv("conv_asleep", "Asleep session", {
        status: "running" as const,
        runner_online: false,
        host_online: true,
      }),
    ]);
    renderSidebar();

    const row = rowFor("Asleep session");
    expect(
      row.querySelector('[data-testid="session-state-badge"][data-state="running"]'),
    ).not.toBeNull();
    expect(isDimmed(row, "Asleep session")).toBe(false);
    expect(idleStoppedText(row)).toBeNull();
  });

  it("keeps the unread dot over the dimming", () => {
    markConversationUnread("conv_asleep", 1_700_000_000);
    mockConversations([
      conv("conv_asleep", "Asleep session", { runner_online: false, host_online: true }),
    ]);
    renderSidebar();

    const row = rowFor("Asleep session");
    expect(
      row.querySelector('[data-testid="session-state-badge"][data-state="unseen"]'),
    ).not.toBeNull();
    expect(isDimmed(row, "Asleep session")).toBe(false);
    expect(idleStoppedText(row)).toBeNull();
  });

  it("leaves an already-muted row to its own treatment", () => {
    mockConversations([
      conv("conv_asleep", "Asleep session", {
        runner_online: false,
        host_online: true,
        labels: { "omnigent.muted": "1" },
      }),
    ]);
    renderSidebar({ info: { ...FALLBACK_SERVER_INFO, session_mute: true } });

    const row = rowFor("Asleep session");
    expect(within(row).getByTestId("conversation-muted-icon")).toBeInTheDocument();
    // The row is dimmed by the viewer's mute, not by the idle stop, so its
    // screen-reader text must not claim one.
    expect(idleStoppedText(row)).toBeNull();
  });
});
