// Tests for the post-unpin Undo toast. Contract: the pill appears only once the
// unpin write lands, Undo re-pins at the session's previous pin value (its old
// Pinned slot) unless it was pinned again meanwhile, and a newer unpin replaces
// the pill instead of stacking. The pill closes on time even while hovered.

import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient } from "@tanstack/react-query";
import { toast } from "sonner";
import { Toaster } from "@/components/ui/sonner";
import { PINNED_CONVERSATIONS_KEY, type Conversation } from "@/hooks/useConversations";
import { PINNED_LABEL_KEY } from "@/lib/sessionListCache";
import { PINNED_CONVERSATION_IDS_STORAGE_KEY } from "./sidebarNav";
import { unpinWithUndo } from "./unpinUndoToast";

const writePin = vi.fn();
let queryClient: QueryClient;

const row = (title: string, pin: string) => ({ title, labels: { [PINNED_LABEL_KEY]: pin } });

beforeEach(() => {
  vi.useFakeTimers({ shouldAdvanceTime: true });
  writePin.mockReset().mockResolvedValue({});
  queryClient = new QueryClient();
  localStorage.clear();
  toast.dismiss();
  render(<Toaster />);
});

afterEach(async () => {
  // Finish Sonner's exit callbacks before the DOM environment is torn down.
  await act(async () => {
    toast.dismiss();
    await vi.runOnlyPendingTimersAsync();
  });
  cleanup();
  queryClient.clear();
  vi.clearAllTimers();
  vi.useRealTimers();
});

describe("unpinWithUndo", () => {
  it("unpins, then offers an Undo that re-pins at the previous pin value", async () => {
    act(() =>
      unpinWithUndo(queryClient, writePin, "conv_a", row("Release notes", "1700000000123")),
    );

    expect(writePin).toHaveBeenCalledWith({ id: "conv_a", pinned: false });
    expect(await screen.findByText("Unpinned session")).toBeInTheDocument();
    expect(screen.getByText("Release notes")).toBeInTheDocument();

    act(() => {
      fireEvent.click(screen.getByRole("button", { name: "Undo" }));
    });
    expect(writePin).toHaveBeenLastCalledWith({
      id: "conv_a",
      pinned: true,
      pinnedAt: 1700000000123,
    });
    await waitFor(() => expect(screen.queryByText("Unpinned session")).not.toBeInTheDocument());
  });

  it.each([true, false])("restores the pin position with a family pin: %s", async (familyPin) => {
    act(() =>
      unpinWithUndo(queryClient, writePin, "conv_a", {
        ...row("Group", "1"),
        family: {
          id: "family",
          representative_id: "conv_a",
          pinned: familyPin,
          ...(familyPin ? { pinned_at: "2000" } : {}),
        },
      }),
    );
    await screen.findByText("Unpinned session");
    queryClient.setQueryData(PINNED_CONVERSATIONS_KEY, {
      conversations: [
        {
          id: "conv_a",
          ...row("Group", "1"),
          family: { id: "family", representative_id: "conv_a", pinned: false },
        },
      ],
      filterHonored: true,
    });
    act(() => fireEvent.click(screen.getByRole("button", { name: "Undo" })));
    expect(writePin).toHaveBeenLastCalledWith({
      id: "conv_a",
      pinned: true,
      pinnedAt: familyPin ? 2000 : 1,
    });
  });

  it("offers nothing when the unpin is refused or fails", async () => {
    writePin.mockRejectedValueOnce(new Error("Still saving your pins."));
    act(() =>
      unpinWithUndo(queryClient, writePin, "conv_a", row("Release notes", "1700000000123")),
    );

    // Let the rejected write settle; no pill should follow it.
    await act(async () => {});
    expect(screen.queryByText("Unpinned session")).not.toBeInTheDocument();
  });

  it("re-pins at the current time when the previous pin value is unknown", async () => {
    // A legacy localStorage pin has no server row, so there's no value to restore.
    act(() => unpinWithUndo(queryClient, writePin, "conv_a", undefined));

    await screen.findByText("Unpinned session");
    act(() => {
      fireEvent.click(screen.getByRole("button", { name: "Undo" }));
    });
    expect(writePin).toHaveBeenLastCalledWith({ id: "conv_a", pinned: true, pinnedAt: undefined });
  });

  it.each([
    [
      "older server representative pin",
      () =>
        queryClient.setQueryData(PINNED_CONVERSATIONS_KEY, {
          conversations: [
            {
              id: "conv_a",
              ...row("Group", "2"),
              family: { id: "family", representative_id: "conv_a", pinned: false },
            },
          ],
          filterHonored: true,
        }),
    ],
    [
      "server pinned cache",
      () =>
        queryClient.setQueryData(PINNED_CONVERSATIONS_KEY, {
          conversations: [{ id: "conv_a", object: "conversation" } as Conversation],
          filterHonored: true,
        }),
    ],
    [
      "legacy local pins",
      () => localStorage.setItem(PINNED_CONVERSATION_IDS_STORAGE_KEY, JSON.stringify(["conv_a"])),
    ],
  ])("leaves a re-pin alone when it lands before Undo (%s)", async (_store, repin) => {
    act(() => unpinWithUndo(queryClient, writePin, "conv_a", row("Release notes", "1")));
    await screen.findByText("Unpinned session");

    // Pinned again (row, header, drag, or another tab) while the pill is up.
    repin();
    act(() => {
      fireEvent.click(screen.getByRole("button", { name: "Undo" }));
    });

    // Only the original unpin was written; the newer pin keeps its slot.
    expect(writePin).toHaveBeenCalledExactlyOnceWith({ id: "conv_a", pinned: false });
  });

  it("replaces the pill on a newer unpin, and Undo restores only that session", async () => {
    act(() => unpinWithUndo(queryClient, writePin, "conv_a", row("First", "1")));
    await screen.findByText("First");
    act(() => unpinWithUndo(queryClient, writePin, "conv_b", row("Second", "2")));
    await screen.findByText("Second");

    await waitFor(() => expect(screen.getAllByText("Unpinned session")).toHaveLength(1));
    act(() => {
      fireEvent.click(screen.getByRole("button", { name: "Undo" }));
    });
    expect(writePin).toHaveBeenLastCalledWith({ id: "conv_b", pinned: true, pinnedAt: 2 });
    expect(writePin).not.toHaveBeenCalledWith(
      expect.objectContaining({ id: "conv_a", pinned: true }),
    );
  });

  // Advance in two steps: Sonner schedules its unmount from an effect.
  const advance = async (ms: number) => {
    await act(async () => {
      await vi.advanceTimersByTimeAsync(ms);
    });
    await act(async () => {
      await vi.advanceTimersByTimeAsync(500);
    });
  };

  it("closes on time even while the pointer rests on the pill", async () => {
    act(() => unpinWithUndo(queryClient, writePin, "conv_a", row("First", "1")));
    // Hovering pauses Sonner's own countdown.
    fireEvent.mouseMove(await screen.findByText("Unpinned session"));

    await advance(3000);
    expect(screen.getByText("Unpinned session")).toBeInTheDocument();
    await advance(2000);
    expect(screen.queryByText("Unpinned session")).not.toBeInTheDocument();
  });

  it("gives a newer unpin its full time after the older pill is closed", async () => {
    act(() => unpinWithUndo(queryClient, writePin, "conv_a", row("First", "1")));
    await screen.findByText("First");
    await advance(3000);
    act(() => {
      fireEvent.click(screen.getByRole("button", { name: "Close toast" }));
    });
    // The next unpin lands while the closed pill is still animating out.
    act(() => unpinWithUndo(queryClient, writePin, "conv_b", row("Second", "2")));
    await screen.findByText("Second");

    // Past the first pill's deadline, the second is still up.
    await advance(3000);
    expect(screen.queryByText("First")).not.toBeInTheDocument();
    expect(screen.getByText("Second")).toBeInTheDocument();
    await advance(2000);
    expect(screen.queryByText("Second")).not.toBeInTheDocument();
    expect(writePin).toHaveBeenCalledTimes(2);
  });
});
