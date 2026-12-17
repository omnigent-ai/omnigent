// Tests for the post-archive Undo toast. The batch is module state, so it's
// reset and leftover toasts are dismissed between cases.

import { act, cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { MemoryRouter } from "react-router-dom";
import { QueryClient } from "@tanstack/react-query";
import { toast } from "sonner";
import type * as SonnerModule from "sonner";
import type { Conversation } from "@/hooks/useConversations";

const mocks = vi.hoisted(() => ({
  undoArchiveConversations: vi.fn(),
  // Durations passed to `toast()` in call order — lets a test assert the pill's
  // computed lifetime directly (deterministic) instead of racing sonner's own
  // close timer in the DOM.
  toastDurations: [] as number[],
}));

// archiveUndoToast only pulls undoArchiveConversations from this module; a
// partial mock keeps the toast logic isolated from cache/network behavior.
vi.mock("@/hooks/useConversations", () => ({
  undoArchiveConversations: mocks.undoArchiveConversations,
}));

// Wrap sonner's real module (so the <Toaster> still renders for the DOM-based
// tests) but record each `toast()` call's duration for the cap assertion. ESM
// exports can't be spied in place, so a pass-through mock is the clean seam.
vi.mock("sonner", async (importOriginal) => {
  const actual = await importOriginal<typeof SonnerModule>();
  const wrapped = ((message: unknown, opts?: { duration?: number }) => {
    if (typeof opts?.duration === "number") mocks.toastDurations.push(opts.duration);
    return (actual.toast as (m: unknown, o?: unknown) => unknown)(message, opts);
  }) as typeof actual.toast;
  Object.assign(wrapped, actual.toast); // carry .dismiss/.message/etc.
  return { ...actual, toast: wrapped };
});

import { showArchiveUndoToast, resetArchiveUndoBatchForTests } from "./archiveUndoToast";
import { Toaster } from "@/components/ui/sonner";

const queryClient = new QueryClient();

/** Minimal Conversation rows keyed by id — the toast only needs id + count. */
const conv = (id: string): Conversation =>
  ({ id, object: "conversation", title: id, created_at: 0, updated_at: 0 }) as Conversation;

const convs = (...ids: string[]) => ids.map(conv);

let navigate: ReturnType<typeof vi.fn>;

function mountToaster() {
  render(
    <MemoryRouter>
      <Toaster />
    </MemoryRouter>,
  );
}

const show = (ids: string[]) =>
  act(() =>
    showArchiveUndoToast(
      queryClient,
      convs(...ids),
      navigate as unknown as Parameters<typeof showArchiveUndoToast>[2],
    ),
  );

beforeEach(() => {
  vi.useFakeTimers();
  mocks.undoArchiveConversations.mockReset().mockResolvedValue(undefined);
  mocks.toastDurations.length = 0;
  resetArchiveUndoBatchForTests();
  navigate = vi.fn();
  toast.dismiss();
});

afterEach(async () => {
  // Unmount before dismissing so Sonner doesn't schedule an uncancelled
  // exit-animation setTimeout that can fire after jsdom teardown.
  cleanup();
  resetArchiveUndoBatchForTests();
  toast.dismiss();
  if (vi.isFakeTimers()) {
    await act(async () => {
      await vi.runAllTimersAsync();
    });
  }
  vi.useRealTimers();
});

describe("showArchiveUndoToast", () => {
  it("uses singular copy for a single session", async () => {
    mountToaster();
    await show(["a"]);
    await act(async () => {
      await vi.advanceTimersByTimeAsync(0);
    });

    expect(screen.getByText("Archived 1 session")).toBeInTheDocument();
    // Never the literal "session(s)".
    expect(screen.queryByText(/session\(s\)/)).not.toBeInTheDocument();
  });

  it("uses plural copy and keeps one toast when archives merge", async () => {
    mountToaster();
    await show(["a"]);
    await show(["b", "c"]);
    await act(async () => {
      await vi.advanceTimersByTimeAsync(0);
    });

    // Still a single toast, now covering all three.
    const titles = screen.getAllByText(/^Archived \d+ sessions?$/);
    expect(titles).toHaveLength(1);
    expect(titles[0]).toHaveTextContent("Archived 3 sessions");
  });

  it("de-dupes ids already in the batch", async () => {
    mountToaster();
    await show(["a"]);
    await show(["a", "b"]);
    await act(async () => {
      await vi.advanceTimersByTimeAsync(0);
    });

    expect(screen.getByText("Archived 2 sessions")).toBeInTheDocument();
  });

  it("undoes the whole merged batch and dismisses the toast", async () => {
    mountToaster();
    await show(["a"]);
    await show(["b", "c"]);
    await act(async () => {
      await vi.advanceTimersByTimeAsync(0);
    });

    screen.getByText("Archived 3 sessions");
    act(() => {
      fireEvent.click(screen.getByRole("button", { name: "Undo" }));
    });

    expect(mocks.undoArchiveConversations).toHaveBeenCalledTimes(1);
    expect(mocks.undoArchiveConversations).toHaveBeenCalledWith(queryClient, convs("a", "b", "c"));
    // The toast dismisses on Undo after Sonner's exit animation.
    await act(async () => {
      await vi.advanceTimersByTimeAsync(500);
    });
    expect(screen.queryByText(/^Archived/)).not.toBeInTheDocument();
  });

  it("starts a fresh batch after an Undo", async () => {
    try {
      mountToaster();
      await show(["a", "b"]);
      await act(async () => {
        await vi.advanceTimersByTimeAsync(0);
      });
      screen.getByText("Archived 2 sessions");
      act(() => {
        fireEvent.click(screen.getByRole("button", { name: "Undo" }));
      });
      expect(mocks.undoArchiveConversations).toHaveBeenLastCalledWith(queryClient, convs("a", "b"));
      // Finish the exit animation before reusing the toast id.
      await act(async () => {
        await vi.runAllTimersAsync();
      });
      expect(screen.queryByText(/^Archived/)).not.toBeInTheDocument();

      // A later archive is its own batch, not appended to the undone one.
      await show(["x"]);
      await act(async () => {
        await vi.advanceTimersByTimeAsync(0);
      });
      screen.getByText("Archived 1 session");
      act(() => {
        fireEvent.click(screen.getByRole("button", { name: "Undo" }));
      });
      expect(mocks.undoArchiveConversations).toHaveBeenLastCalledWith(queryClient, convs("x"));
    } finally {
      // Unmount to cancel close timers, then drain queued removal callbacks.
      cleanup();
      await act(async () => {
        await vi.runAllTimersAsync();
      });
      vi.useRealTimers();
    }
  });

  it("navigates to the archived-sessions settings page via View archived", async () => {
    mountToaster();
    await show(["a"]);
    await act(async () => {
      await vi.advanceTimersByTimeAsync(0);
    });

    screen.getByText("Archived 1 session");
    act(() => {
      fireEvent.click(screen.getByRole("button", { name: "View archived" }));
    });
    expect(navigate).toHaveBeenCalledWith("/settings/archived");
    await act(async () => {
      await vi.advanceTimersByTimeAsync(500);
    });
    expect(screen.queryByText(/^Archived/)).not.toBeInTheDocument();
  });

  it("dismisses via the close button without undoing, and drops the batch", async () => {
    mountToaster();
    await show(["a", "b"]);
    await act(async () => {
      await vi.advanceTimersByTimeAsync(0);
    });

    screen.getByText("Archived 2 sessions");
    act(() => {
      fireEvent.click(screen.getByRole("button", { name: "Close toast" }));
    });
    await act(async () => {
      await vi.advanceTimersByTimeAsync(500);
    });
    expect(screen.queryByText(/^Archived/)).not.toBeInTheDocument();
    expect(mocks.undoArchiveConversations).not.toHaveBeenCalled();

    // The dismissed batch is gone: the next archive's Undo covers only itself.
    await show(["c"]);
    await act(async () => {
      await vi.advanceTimersByTimeAsync(0);
    });
    screen.getByText("Archived 1 session");
    act(() => {
      fireEvent.click(screen.getByRole("button", { name: "Undo" }));
    });
    expect(mocks.undoArchiveConversations).toHaveBeenLastCalledWith(queryClient, convs("c"));
  });

  it("keeps a new archive's pill and batch when it follows a close at once", async () => {
    mountToaster();
    await show(["a", "b"]);
    await act(async () => {
      await vi.advanceTimersByTimeAsync(0);
    });
    act(() => {
      fireEvent.click(screen.getByRole("button", { name: "Close toast" }));
    });
    // Archive again while the closed pill is still leaving the screen.
    await act(async () => {
      await vi.advanceTimersByTimeAsync(50);
    });
    await show(["c"]);
    // The leaving pill's Undo must not act on the new batch.
    const leavingPill = screen.getByText("Archived 2 sessions").closest("li");
    expect(leavingPill).not.toBeNull();
    act(() => {
      fireEvent.click(within(leavingPill!).getByRole("button", { name: "Undo" }));
    });
    expect(mocks.undoArchiveConversations).not.toHaveBeenCalled();
    await act(async () => {
      await vi.advanceTimersByTimeAsync(100);
    });
    await act(async () => {
      await vi.advanceTimersByTimeAsync(500);
    });

    expect(screen.getByText("Archived 1 session")).toBeInTheDocument();
    act(() => {
      fireEvent.click(screen.getByRole("button", { name: "Undo" }));
    });
    expect(mocks.undoArchiveConversations).toHaveBeenLastCalledWith(queryClient, convs("c"));
  });

  it("closes at the batch deadline even while the pointer rests on the pill", async () => {
    mountToaster();
    await show(["a"]);
    await act(async () => {
      await vi.advanceTimersByTimeAsync(0);
    });

    // Hovering pauses Sonner's own 3s countdown.
    fireEvent.mouseMove(screen.getByText("Archived 1 session"));
    await act(async () => {
      await vi.advanceTimersByTimeAsync(4000);
    });
    // A merge while hovered updates the pill without moving the deadline.
    await show(["b"]);
    await act(async () => {
      await vi.advanceTimersByTimeAsync(0);
    });
    expect(screen.getByText("Archived 2 sessions")).toBeInTheDocument();

    // The 5s deadline from the first archive still closes it, and drops the batch.
    // Advance in two steps: Sonner schedules its unmount from an effect.
    await act(async () => {
      await vi.advanceTimersByTimeAsync(1100);
    });
    await act(async () => {
      await vi.advanceTimersByTimeAsync(500);
    });
    expect(screen.queryByText(/^Archived/)).not.toBeInTheDocument();
    await show(["c"]);
    await act(async () => {
      await vi.advanceTimersByTimeAsync(0);
    });
    expect(screen.getByText("Archived 1 session")).toBeInTheDocument();
  });

  it("bounds the merged pill by an absolute deadline instead of resetting it", async () => {
    // Regression: batched sidebar cleanup. Merges must NOT reset a fresh 3s
    // countdown — the batch's life is bounded from the first archive (5s cap,
    // below the 8s server grace), so the pill can't linger past the earliest
    // session's teardown and offer an Undo for an already-stopped runner.
    //
    // Assert on the `duration` this module passes to sonner, not on the pill's
    // DOM close time: whether sonner restarts its own timer when a toast is
    // updated in place is an implementation detail (and races under fake
    // timers), while the shrinking `duration` is exactly what we control.
    vi.setSystemTime(0);
    try {
      await show(["a"]); // t=0
      await act(async () => {
        await vi.advanceTimersByTimeAsync(2000);
      });
      await show(["b"]); // t=2s
      await act(async () => {
        await vi.advanceTimersByTimeAsync(2000);
      });
      await show(["c"]); // t=4s

      // First archive gets the full single-archive duration; merges shrink
      // toward the 5s absolute deadline and never reset to a fresh 3s:
      //   t=0 → min(3000, 5000-0)    = 3000
      //   t=2 → min(3000, 5000-2000) = 3000
      //   t=4 → min(3000, 5000-4000) = 1000  (closes at t=5s, not t=4+3=7s)
      expect(mocks.toastDurations).toEqual([3000, 3000, 1000]);
    } finally {
      cleanup();
      resetArchiveUndoBatchForTests();
      toast.dismiss();
      await act(async () => {
        await vi.runAllTimersAsync();
      });
      vi.useRealTimers();
    }
  });

  it("starts a fresh batch for an archive after the deadline", async () => {
    // An archive arriving past the deadline must not resurrect the old batch's
    // pill; it begins its own window.
    vi.setSystemTime(0);
    try {
      mountToaster();
      await show(["old"]);
      // Advance past the 5s deadline so the old batch is finished.
      await act(async () => {
        await vi.advanceTimersByTimeAsync(6000);
      });
      await show(["new"]);
      await act(async () => {
        await vi.advanceTimersByTimeAsync(0);
      });
      expect(screen.getByText("Archived 1 session")).toBeInTheDocument();
      act(() => {
        fireEvent.click(screen.getByRole("button", { name: "Undo" }));
      });
      // Only the fresh id, never the expired "old".
      expect(mocks.undoArchiveConversations).toHaveBeenLastCalledWith(queryClient, convs("new"));
    } finally {
      cleanup();
      resetArchiveUndoBatchForTests();
      toast.dismiss();
      await act(async () => {
        await vi.runAllTimersAsync();
      });
      vi.useRealTimers();
    }
  });
});
