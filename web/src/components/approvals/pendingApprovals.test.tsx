import { act, renderHook, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import type { ReactNode } from "react";
import { afterEach, describe, expect, it, vi } from "vitest";

import type { Conversation } from "@/hooks/useConversations";
import { type InboxItem, collectInboxItems } from "@/lib/inbox";
import { resetLocalElicitationResolutionsForTests } from "@/lib/localElicitationResolutions";
import * as sessionsApi from "@/lib/sessionsApi";

import {
  pendingSnapshotRefetchDelayMs,
  useApprovalVerdicts,
  usePendingApprovalItems,
} from "./pendingApprovals";

vi.mock("@/lib/sessionsApi", async (importActual) => ({
  ...(await importActual<typeof sessionsApi>()),
  approve: vi.fn(),
}));

function mockSnapshot(pending: Record<string, unknown>[] = []) {
  const fetch = vi.fn(async (_url: string) =>
    Response.json({
      id: "sess_1",
      items: [],
      pending_elicitations: pending,
      usage_included: false,
    }),
  );
  vi.stubGlobal("fetch", fetch);
  return fetch;
}

function conversation(): Conversation {
  return {
    id: "sess_1",
    title: "Deploy check",
    updated_at: 1_700_000_000,
    created_at: 1_700_000_000,
    pending_elicitations_count: 1,
  } as Conversation;
}

/** One waiting prompt under `elicitationId`, asking about `message`. */
function promptItems(elicitationId: string, message: string): InboxItem[] {
  return collectInboxItems([
    {
      row: conversation(),
      pendingElicitations: [
        { elicitation_id: elicitationId, params: { message, mode: "form", requested_schema: {} } },
      ],
    },
  ]);
}

const wrapper = ({ children }: { children: ReactNode }) => (
  <QueryClientProvider client={new QueryClient()}>{children}</QueryClientProvider>
);

/** A promise the test settles by hand, to land a late rejection. */
function deferred() {
  let reject!: (error: unknown) => void;
  const promise = new Promise((_resolve, fail) => {
    reject = fail;
  });
  return { promise, reject };
}

afterEach(() => {
  resetLocalElicitationResolutionsForTests();
  vi.mocked(sessionsApi.approve).mockReset();
  vi.unstubAllGlobals();
  vi.useRealTimers();
});

describe("usePendingApprovalItems — unsettled snapshot re-reads", () => {
  it("reads a mirrored prompt without requesting the transcript, liveness or usage", async () => {
    const fetch = mockSnapshot([
      {
        elicitation_id: "eli_1",
        params: {
          message: "Continue?",
          mode: "form",
          requested_schema: {},
          target_session_id: "child",
        },
      },
    ]);
    const { result } = renderHook(() => usePendingApprovalItems([conversation()]), { wrapper });
    await waitFor(() => expect(result.current.items[0]?.resolveSessionId).toBe("child"));
    const params = new URL(fetch.mock.calls[0][0], location.origin).searchParams;
    expect(params.get("include_items")).toBe("false");
    expect(params.get("include_liveness")).toBe("false");
    expect(params.get("include_usage")).toBe("false");
  });

  it("doubles the delay from 1 s and caps it at 15 s", () => {
    const delays = [1, 2, 3, 4, 5, 6, 10].map(pendingSnapshotRefetchDelayMs);
    expect(delays).toEqual([1000, 2000, 4000, 8000, 15_000, 15_000, 15_000]);
  });

  it("backs off re-reading a snapshot that still lists no prompts", async () => {
    vi.useFakeTimers();
    const fetch = mockSnapshot();
    renderHook(() => usePendingApprovalItems([conversation()]), { wrapper });
    const reads = () => fetch.mock.calls.length;

    await vi.advanceTimersByTimeAsync(0);
    expect(reads()).toBe(1);
    // Re-reads land 1 s, 2 s, 4 s and 8 s apart, then every 15 s.
    await vi.advanceTimersByTimeAsync(1000);
    expect(reads()).toBe(2);
    await vi.advanceTimersByTimeAsync(2000);
    expect(reads()).toBe(3);
    await vi.advanceTimersByTimeAsync(4000);
    expect(reads()).toBe(4);
    await vi.advanceTimersByTimeAsync(8000);
    expect(reads()).toBe(5);
    await vi.advanceTimersByTimeAsync(14_999);
    expect(reads()).toBe(5);
    await vi.advanceTimersByTimeAsync(1);
    expect(reads()).toBe(6);
  });

  it("restarts at 1 s when the session row changes", async () => {
    vi.useFakeTimers();
    const fetch = mockSnapshot();
    // One client across rerenders, so only the row change can reset the schedule.
    const queryClient = new QueryClient();
    const { rerender } = renderHook(({ rows }) => usePendingApprovalItems(rows), {
      wrapper: ({ children }: { children: ReactNode }) => (
        <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>
      ),
      initialProps: { rows: [conversation()] },
    });
    const reads = () => fetch.mock.calls.length;
    // Reads at 0, 1 s and 3 s; the next is 4 s away.
    await vi.advanceTimersByTimeAsync(3000);
    expect(reads()).toBe(3);

    // An unchanged row keeps the current delay.
    rerender({ rows: [conversation()] });
    await vi.advanceTimersByTimeAsync(1000);
    expect(reads()).toBe(3);

    rerender({ rows: [{ ...conversation(), updated_at: 1_700_000_001 }] });
    await vi.advanceTimersByTimeAsync(0);
    expect(reads()).toBe(4);
    await vi.advanceTimersByTimeAsync(1000);
    expect(reads()).toBe(5);
  });
});

describe("useApprovalVerdicts — send failures belong to their request", () => {
  it("shows a failed send for its own request and not for a request that reuses its prompt id", async () => {
    const first = promptItems("eli_1", "Run command A");
    const second = promptItems("eli_1", "Run command B");
    vi.mocked(sessionsApi.approve).mockRejectedValueOnce(new TypeError("Failed to fetch"));
    const { result, rerender } = renderHook(
      ({ items }: { items: InboxItem[] }) => useApprovalVerdicts(items, "1"),
      { initialProps: { items: first }, wrapper },
    );

    await act(async () => {
      result.current.makeSubmit(first[0]!)("eli_1", "accept");
    });
    await waitFor(() => expect(result.current.failureFor(first[0]!)).not.toBeNull());

    rerender({ items: second });
    expect(result.current.failureFor(second[0]!)).toBeNull();
  });

  it("drops a late rejection for a prompt id that now names a different request", async () => {
    const first = promptItems("eli_1", "Run command A");
    const second = promptItems("eli_1", "Run command B");
    const late = deferred();
    vi.mocked(sessionsApi.approve).mockReturnValueOnce(late.promise as never);
    const { result, rerender } = renderHook(
      ({ items }: { items: InboxItem[] }) => useApprovalVerdicts(items, "1"),
      { initialProps: { items: first }, wrapper },
    );

    await act(async () => {
      result.current.makeSubmit(first[0]!)("eli_1", "accept");
    });
    rerender({ items: second });
    await act(async () => {
      late.reject(new TypeError("Failed to fetch"));
    });

    expect(result.current.failureFor(second[0]!)).toBeNull();
    expect(result.current.failureFor(first[0]!)).toBeNull();
  });

  it("still shows a late rejection for the request that was sent", async () => {
    const first = promptItems("eli_1", "Run command A");
    const late = deferred();
    vi.mocked(sessionsApi.approve).mockReturnValueOnce(late.promise as never);
    const { result } = renderHook(
      ({ items }: { items: InboxItem[] }) => useApprovalVerdicts(items, "1"),
      { initialProps: { items: first }, wrapper },
    );

    await act(async () => {
      result.current.makeSubmit(first[0]!)("eli_1", "accept");
    });
    await act(async () => {
      late.reject(new TypeError("Failed to fetch"));
    });

    expect(result.current.failureFor(first[0]!)).toMatchObject({ reason: "offline" });
  });
});
