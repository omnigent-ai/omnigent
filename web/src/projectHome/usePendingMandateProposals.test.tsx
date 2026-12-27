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

/** Answers each proposals read with `status(read)`, and *items* when it's 200. */
function serve(status: (read: number) => number, items: object[] = [{ id: "proposal-1" }]) {
  let reads = 0;
  vi.stubGlobal(
    "fetch",
    vi.fn(async () => {
      reads += 1;
      const code = status(reads);
      const body =
        code === 200
          ? { items, next_cursor: null }
          : { error: { code: "unavailable", message: "Unavailable" } };
      return new Response(JSON.stringify(body), {
        status: code,
        headers: { "Content-Type": "application/json" },
      });
    }),
  );
  return () => reads;
}

interface Gate {
  projectId: string | null;
  canAccept: boolean;
  betaAvailable: boolean;
}
const OPEN: Gate = { projectId: PROJECT_ID, canAccept: true, betaAvailable: true };

/** The count for a viewer behind `gate`, whose inputs a rerender can change. */
function renderCount(gate: Partial<Gate> = {}) {
  vi.useFakeTimers();
  const client = new QueryClient({ defaultOptions: { queries: APP_QUERY_DEFAULTS } });
  const wrapper = ({ children }: { children: ReactNode }) => (
    <QueryClientProvider client={client}>{children}</QueryClientProvider>
  );
  return renderHook(
    (props: Gate) =>
      usePendingMandateProposals(props.projectId, props.canAccept, props.betaAvailable),
    { wrapper, initialProps: { ...OPEN, ...gate } },
  );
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

// A numeric session id, as some deployments write them, not 32 hex.
const SESSION = "9007199254740993";

it.each([
  [
    // Only its mark says so: no newer one from its session waits.
    "says so",
    [
      { id: "proposal-1", text: "a", source_session_id: SESSION, updated_at: 1, replaced: true },
      { id: "proposal-2", text: "b", source_session_id: "another-session", updated_at: 2 },
    ],
  ],
  [
    "only lists a newer one from its session",
    [
      { id: "proposal-1", text: "a", source_session_id: SESSION, updated_at: 1 },
      { id: "proposal-2", text: "b", source_session_id: SESSION, updated_at: 2 },
    ],
  ],
])("leaves out a proposal an older server lists replaced, when it %s", async (_case, items) => {
  serve(() => 200, items);
  const count = renderCount();
  await advance(1_000);
  expect(count.result.current).toBe(1);
});

it.each([401, 403, 404])(
  "drops the count and stops re-reading once the server answers %i",
  async (code) => {
    let refused = false;
    const reads = serve(() => (refused ? code : 200));
    const count = renderCount();
    await advance(1_000);
    expect(count.result.current).toBe(1);
    const before = reads();
    refused = true;
    // The next minute's read is refused, and nothing retries it.
    await advance(60_000);
    expect(count.result.current).toBe(0);
    expect(reads()).toBe(before + 1);
    await advance(180_000);
    expect(reads()).toBe(before + 1);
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
  const count = renderCount({ canAccept: false });
  await advance(120_000);
  expect(reads()).toBe(0);
  expect(count.result.current).toBe(0);
});

it.each<[string, Partial<Gate>]>([
  ["the viewer can't accept any more", { canAccept: false }],
  ["beta is turned off", { betaAvailable: false }],
  ["the project goes away", { projectId: null }],
])("drops the count and stops re-reading when %s", async (_name, change) => {
  const reads = serve(() => 200);
  const count = renderCount();
  await advance(1_000);
  expect(count.result.current).toBe(1);
  count.rerender({ ...OPEN, ...change });
  expect(count.result.current).toBe(0);
  const settled = reads();
  await advance(180_000);
  expect(reads()).toBe(settled);
});
