// The sidebar's idle-stopped treatment: a session whose agent stopped after the
// idle timeout shows the row's muted session style plus a disconnected icon in
// the trailing slot, while a live idle session, a working session, and a
// session still inside its startup grace show nothing (or their own state).
import { cleanup, screen, within } from "@testing-library/react";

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

const ASLEEP = conv("conv_asleep", "Asleep session", {
  runner_online: false,
  host_online: true,
});
const LIVE_IDLE = conv("conv_live", "Live idle session", {
  runner_online: true,
  host_online: true,
});

function mockConversations(conversations: Conversation[]) {
  useConvMock.mockImplementation(() => conversationPage(conversations));
}

function rowFor(title: string): HTMLElement {
  return screen.getByRole("link", { name: new RegExp(title) }).closest("li") as HTMLElement;
}

function idleStoppedBadge(row: HTMLElement): Element | null {
  return row.querySelector('[data-testid="session-state-badge"][data-state="idle_stopped"]');
}

function titleSpan(row: HTMLElement, title: string): HTMLElement | null {
  const link = within(row).getByRole("link", { name: new RegExp(title) });
  return link.querySelector("span.relative");
}

function seedBothRead() {
  seedReadState([
    { id: ASLEEP.id, updated_at: ASLEEP.updated_at },
    { id: LIVE_IDLE.id, updated_at: LIVE_IDLE.updated_at },
  ]);
}

beforeEach(() => {
  resetRunnerEverOnlineForTests();
  resetReadStateForTests();
  seedBothRead();
  mockConversations([ASLEEP, LIVE_IDLE]);
});

afterEach(() => {
  cleanup();
  resetRunnerEverOnlineForTests();
});

describe("sidebar idle-stopped row", () => {
  it("shows the muted title style and the stopped icon on a runner-down, host-up row", () => {
    renderSidebar();

    const row = rowFor("Asleep session");
    const badge = idleStoppedBadge(row);
    expect(badge).not.toBeNull();
    expect(badge).toHaveAttribute(
      "aria-label",
      "Agent stopped after being idle. Your next message restarts it.",
    );
    expect(badge?.querySelector("svg.lucide-unplug")).not.toBeNull();
    // The row reuses the muted session style for its title.
    expect(titleSpan(row, "Asleep session")).toHaveClass("text-muted-foreground");
  });

  it("shows nothing on a live idle session", () => {
    renderSidebar();

    const row = rowFor("Live idle session");
    expect(idleStoppedBadge(row)).toBeNull();
    expect(row.querySelector('[data-testid="session-state-badge"]')).toBeNull();
    expect(titleSpan(row, "Live idle session")).not.toHaveClass("text-muted-foreground");
  });

  it("keeps the working session's own state instead of the stopped icon", () => {
    mockConversations([
      { ...ASLEEP, status: "running" as const },
      { ...LIVE_IDLE, status: "running" as const, background_work_running: true },
    ]);
    renderSidebar();

    const row = rowFor("Asleep session");
    expect(
      row.querySelector('[data-testid="session-state-badge"][data-state="running"]'),
    ).not.toBeNull();
    expect(idleStoppedBadge(row)).toBeNull();
  });

  it("keeps the unread dot over the stopped icon", () => {
    markConversationUnread(ASLEEP.id, ASLEEP.updated_at);
    renderSidebar();

    const row = rowFor("Asleep session");
    expect(
      row.querySelector('[data-testid="session-state-badge"][data-state="unseen"]'),
    ).not.toBeNull();
    expect(idleStoppedBadge(row)).toBeNull();
  });

  it("waits out the startup grace for a fresh session whose runner never registered", () => {
    mockConversations([
      conv("conv_fresh", "Fresh session", {
        runner_online: false,
        host_online: true,
        created_at: Math.floor(Date.now() / 1000) - 10,
      }),
    ]);
    renderSidebar();

    expect(idleStoppedBadge(rowFor("Fresh session"))).toBeNull();
  });

  it("shows inside the grace once the runner was seen online and dropped", () => {
    markRunnerOnline(ASLEEP.id);
    mockConversations([
      {
        ...ASLEEP,
        created_at: Math.floor(Date.now() / 1000) - 10,
      },
    ]);
    renderSidebar();

    expect(idleStoppedBadge(rowFor("Asleep session"))).not.toBeNull();
  });

  it("tells a read-only viewer the agent stopped, without the restart line", () => {
    mockConversations([{ ...ASLEEP, permission_level: 1 }]);
    renderSidebar();

    const badge = idleStoppedBadge(rowFor("Asleep session"));
    expect(badge).not.toBeNull();
    expect(badge).toHaveAttribute("aria-label", "Agent stopped after being idle");
  });

  it("keeps the muted row's bell icon instead of the stopped icon", () => {
    mockConversations([{ ...ASLEEP, labels: { "omnigent.muted": "1" } }]);
    renderSidebar({ info: { ...FALLBACK_SERVER_INFO, session_mute: true } });

    const row = rowFor("Asleep session");
    expect(within(row).getByTestId("conversation-muted-icon")).toBeInTheDocument();
    expect(idleStoppedBadge(row)).toBeNull();
  });
});
