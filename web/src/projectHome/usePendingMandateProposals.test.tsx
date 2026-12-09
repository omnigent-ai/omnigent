// The proposals count re-reads on a timer under the app's query defaults, and stops only when
// the server refuses for good.
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, renderHook } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, expect, it, vi } from "vitest";
import { APP_QUERY_DEFAULTS } from "@/lib/queryRetry";
import { usePendingMandateProposals } from "./usePendingMandateProposals";

const PROJECT_ID = "0123456789abcdef0123456789abcdef";

afterEach(() => {
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

/** Answers each proposals read with `status(read)`, one proposal when it's 200. */
function serve(status: (read: number) => number) {
  let reads = 0;
  vi.stubGlobal(
    "fetch",
    vi.fn(async () => {
      reads += 1;
      const code = status(reads);
      const body =
        code === 200
          ? { items: [{ id: "proposal-1" }], next_cursor: null }
          : { error: { code: "unavailable", message: "Unavailable" } };
      return new Response(JSON.stringify(body), {
        status: code,
        headers: { "Content-Type": "application/json" },
      });
    }),
  );
  return () => reads;
}

function renderCount(canAccept = true) {
  vi.useFakeTimers();
  const client = new QueryClient({ defaultOptions: { queries: APP_QUERY_DEFAULTS } });
  const wrapper = ({ children }: { children: ReactNode }) => (
    <QueryClientProvider client={client}>{children}</QueryClientProvider>
  );
  return renderHook(() => usePendingMandateProposals(PROJECT_ID, canAccept, true), { wrapper });
}

const advance = (ms: number) => act(() => vi.advanceTimersByTimeAsync(ms));

it("re-reads the count every minute", async () => {
  const reads = serve(() => 200);
  const count = renderCount();
  await advance(1_000);
  expect(count.result.current).toBe(1);
  expect(reads()).toBe(1);
  await advance(60_000);
  expect(reads()).toBe(2);
});

it.each([401, 403, 404])(
  "drops the count and stops re-reading once the server answers %i",
  async (code) => {
    let refused = false;
    const reads = serve(() => (refused ? code : 200));
    const count = renderCount();
    await advance(1_000);
    expect(count.result.current).toBe(1);
    refused = true;
    // The next minute's read is refused; let the app's retries settle.
    await advance(120_000);
    expect(count.result.current).toBe(0);
    const settled = reads();
    await advance(180_000);
    expect(reads()).toBe(settled);
  },
);

it("keeps re-reading after a passing failure, and counts once a read succeeds", async () => {
  let failing = true;
  const reads = serve(() => (failing ? 503 : 200));
  const count = renderCount();
  await advance(60_000);
  expect(count.result.current).toBe(0);
  const failed = reads();
  failing = false;
  await advance(120_000);
  expect(reads()).toBeGreaterThan(failed);
  expect(count.result.current).toBe(1);
});

it("reads nothing for a viewer who can't accept proposals", async () => {
  const reads = serve(() => 200);
  const count = renderCount(false);
  await advance(120_000);
  expect(reads()).toBe(0);
  expect(count.result.current).toBe(0);
});
