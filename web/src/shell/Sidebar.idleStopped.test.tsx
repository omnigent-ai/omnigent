// The sidebar's idle-stopped treatment: a session whose agent stopped after the
// idle timeout dims like a muted session and names the reason to screen
// readers, while a live idle session, a working session, and a session still
// inside its startup grace read normally. The liveness updates ride the same
// row object, so these tests also pin the row memo comparator.
import { act, cleanup, renderHook, screen, within } from "@testing-library/react";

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
  type ReadStateSeed,
} from "@/hooks/useUnseenConversations";
import { clearSessionDrafts, setSessionDraft } from "@/lib/sessionDrafts";
import { resetRunnerEverOnlineForTests } from "@/hooks/sessionIdleStopped";
import { useSessionIndicatorState } from "@/hooks/useSessionIndicatorState";
import { STARTING_GRACE_S } from "@/hooks/useSessionLiveness";
import { FALLBACK_SERVER_INFO } from "@/lib/capabilities";
import { renderSidebar } from "@/test/sidebarTestHelpers";
import { conversationPage } from "@/test/sidebarMockHelpers";

const useConvMock = vi.mocked(useConversations);

const CONV_ID = "conv_asleep";
const TITLE = "Asleep session";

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

const asleepRow = (runnerOnline: boolean, partial: Partial<Conversation> = {}) =>
  conv(CONV_ID, TITLE, { runner_online: runnerOnline, host_online: true, ...partial });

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

function idleStoppedText(row: HTMLElement, title: string = TITLE): Element | null {
  const link = within(row).getByRole("link", { name: new RegExp(title) });
  return (
    [...link.querySelectorAll("span.sr-only")].find((el) =>
      el.textContent?.includes("Agent stopped after being idle"),
    ) ?? null
  );
}

function seedRead(seed: ReadStateSeed) {
  seedReadState([seed]);
}

beforeEach(() => {
  resetRunnerEverOnlineForTests();
  resetReadStateForTests();
});

afterEach(() => {
  cleanup();
  resetRunnerEverOnlineForTests();
  clearSessionDrafts();
});

describe("sidebar idle-stopped row", () => {
  it("dims with the muted style on same-row liveness updates, live → runner down → host down", () => {
    mockConversations([asleepRow(true)]);
    seedRead({ id: CONV_ID, updated_at: 1_700_000_000 });
    const { setOpen } = renderSidebar();

    // Live idle: a live runner never dims.
    const row = rowFor(TITLE);
    expect(isDimmed(row, TITLE)).toBe(false);
    expect(idleStoppedText(row)).toBeNull();

    // The runner's idle shutdown changes only the row's liveness fields.
    mockConversations([asleepRow(false)]);
    act(() => setOpen(false));
    act(() => setOpen(true));

    expect(isDimmed(row, TITLE)).toBe(true);
    expect(idleStoppedText(row)).toHaveTextContent("Agent stopped after being idle");

    // A host-offline update must clear the treatment the same way.
    mockConversations([conv(CONV_ID, TITLE, { runner_online: false, host_online: false })]);
    act(() => setOpen(false));
    act(() => setOpen(true));

    expect(isDimmed(row, TITLE)).toBe(false);
    expect(idleStoppedText(row)).toBeNull();
  });

  it("dims a recent session's runner drop without waiting out the grace", () => {
    // Rendered online first: the row itself registers the runner as seen, so
    // its drop is a real stop even inside the startup grace.
    const recent = Math.floor(Date.now() / 1000) - 10;
    mockConversations([asleepRow(true, { created_at: recent })]);
    seedRead({ id: CONV_ID, updated_at: 1_700_000_000 });
    const { setOpen } = renderSidebar();

    expect(isDimmed(rowFor(TITLE), TITLE)).toBe(false);

    mockConversations([asleepRow(false, { created_at: recent })]);
    act(() => setOpen(false));
    act(() => setOpen(true));

    const row = rowFor(TITLE);
    expect(isDimmed(row, TITLE)).toBe(true);
    expect(idleStoppedText(row)).toHaveTextContent("Agent stopped after being idle");
  });

  it("dims once the startup grace lapses with no data change", () => {
    vi.useFakeTimers();
    try {
      const createdAt = 1_800_000_000;
      vi.setSystemTime((createdAt + 10) * 1000);
      mockConversations([asleepRow(false, { created_at: createdAt })]);
      seedRead({ id: CONV_ID, updated_at: 1_700_000_000 });
      renderSidebar();

      const row = rowFor(TITLE);
      expect(isDimmed(row, TITLE)).toBe(false);
      expect(idleStoppedText(row)).toBeNull();

      // Only the clock moves past the 45 s startup grace.
      act(() => vi.advanceTimersByTime(36_000));

      expect(isDimmed(row, TITLE)).toBe(true);
      expect(idleStoppedText(row)).toHaveTextContent("Agent stopped after being idle");
    } finally {
      vi.useRealTimers();
    }
  });

  it("dims when the grace deadline falls between one render's clock reads", () => {
    vi.useFakeTimers();
    const createdAt = 1_800_000_000;
    const graceEndsAt = (createdAt + STARTING_GRACE_S) * 1000;
    // The first clock read of the render lands just before the deadline; any
    // later read lands well past it. A render that samples the clock twice
    // would compute eligibility undimmed and schedule no timer — stuck.
    const nowSpy = vi
      .spyOn(Date, "now")
      .mockReturnValueOnce(graceEndsAt - 1000)
      .mockReturnValue(graceEndsAt + 60_000);
    try {
      const { result } = renderHook(() =>
        useSessionIndicatorState(asleepRow(false, { created_at: createdAt }), false),
      );
      expect(result.current.isIdleStopped).toBe(false);

      act(() => {
        vi.advanceTimersByTime(2000);
      });

      expect(result.current.isIdleStopped).toBe(true);
    } finally {
      nowSpy.mockRestore();
      vi.useRealTimers();
    }
  });

  it("yields to a live draft and restores when it clears, without conversation changes", () => {
    mockConversations([asleepRow(false)]);
    seedRead({ id: CONV_ID, updated_at: 1_700_000_000 });
    renderSidebar();

    const row = rowFor(TITLE);
    expect(isDimmed(row, TITLE)).toBe(true);
    expect(idleStoppedText(row)).toHaveTextContent("Agent stopped after being idle");

    act(() => {
      setSessionDraft(CONV_ID, { text: "half-written message", files: [] });
    });
    expect(isDimmed(row, TITLE)).toBe(false);
    expect(idleStoppedText(row)).toBeNull();

    act(() => {
      setSessionDraft(CONV_ID, { text: "", files: [] });
    });
    expect(isDimmed(row, TITLE)).toBe(true);
    expect(idleStoppedText(row)).toHaveTextContent("Agent stopped after being idle");
  });

  it("yields to working and unread states", () => {
    const working = conv("conv_working", "Working session", {
      status: "running" as const,
      runner_online: false,
      host_online: true,
    });
    const unread = asleepRow(false, { id: "conv_unread", title: "Unread session" });
    mockConversations([working, unread]);
    seedRead(working);
    seedRead(unread);
    markConversationUnread(unread.id, unread.updated_at);
    renderSidebar();

    const workingRow = rowFor("Working session");
    expect(
      workingRow.querySelector('[data-testid="session-state-badge"][data-state="running"]'),
    ).not.toBeNull();
    expect(isDimmed(workingRow, "Working session")).toBe(false);
    expect(idleStoppedText(workingRow, "Working session")).toBeNull();

    const unreadRow = rowFor("Unread session");
    expect(
      unreadRow.querySelector('[data-testid="session-state-badge"][data-state="unseen"]'),
    ).not.toBeNull();
    expect(isDimmed(unreadRow, "Unread session")).toBe(false);
    expect(idleStoppedText(unreadRow, "Unread session")).toBeNull();
  });

  it("leaves an already-muted row to its own treatment", () => {
    mockConversations([
      conv(CONV_ID, TITLE, {
        runner_online: false,
        host_online: true,
        labels: { "omnigent.muted": "1" },
      }),
    ]);
    renderSidebar({ info: { ...FALLBACK_SERVER_INFO, session_mute: true } });

    const row = rowFor(TITLE);
    expect(within(row).getByTestId("conversation-muted-icon")).toBeInTheDocument();
    // The row is dimmed by the viewer's mute, not by the idle stop, so its
    // screen-reader text must not claim one.
    expect(idleStoppedText(row)).toBeNull();
  });
});
